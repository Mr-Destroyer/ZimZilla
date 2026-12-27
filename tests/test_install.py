"""Regression suite for the one-line installer and the launcher it writes.

Run:  python tests/test_install.py

Hermetic: no network, no real dependencies. It builds a throwaway git repo to
stand in for the upstream, runs install.sh against it with the dependency and
credential steps switched off, and checks the install layout it produces — the
checkout, the launcher shim, and the interpreter the launcher then chooses.

What is being protected is the promise install.sh makes: `zimzilla` on PATH,
running the checkout's own venv, from any directory, with no activation. The
parts that break silently are the two that decide *which* interpreter runs — the
shim's ZIMZILLA_ROOT and the launcher's root derivation — so those are asserted
directly, by reading the path the launcher reports in its failure message, not
merely by exit code.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, extra: str = "") -> None:
    RESULTS.append((name, ok, extra))


def run(argv: list[str], *, env: dict, cwd: Path | str, stdin: str | None = None):
    """Run a command, returning (returncode, stdout, stderr). Never raises."""
    proc = subprocess.run(
        argv,
        cwd=str(cwd),
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout, proc.stderr


def base_env(home: Path) -> dict:
    """A clean environment: a temp HOME, no inherited venv, real PATH.

    XDG_DATA_HOME is pinned into the temp HOME too. install.sh honours it, so an
    operator who exports it (common on Arch) would otherwise send the test's
    clone into their real ~/.local/share — the test must not depend on the
    ambient environment to stay inside its sandbox.
    """
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["XDG_DATA_HOME"] = str(home / ".local" / "share")
    for var in ("VIRTUAL_ENV", "ZIMZILLA_ROOT", "ZIMZILLA_INSTALL_DIR",
                "ZIMZILLA_BIN_DIR", "ZIMZILLA_SKIP_DEPS", "ZIMZILLA_SKIP_SETUP"):
        env.pop(var, None)
    return env


def make_source(td: Path) -> Path:
    """A minimal git repo to clone: the launcher, requirements, a setup stub."""
    src = td / "src"
    (src / "packaging").mkdir(parents=True)
    shutil.copy(ROOT / "packaging" / "zimzilla", src / "packaging" / "zimzilla")
    os.chmod(src / "packaging" / "zimzilla", 0o755)
    # Empty (comment-only) so the launcher's dependency sync, if it ever runs,
    # is a no-op rather than a network fetch.
    (src / "requirements.txt").write_text("# no deps in this test\n")
    (src / "setup.sh").write_text("#!/usr/bin/env bash\necho setup-stub\n")
    os.chmod(src / "setup.sh", 0o755)

    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
    subprocess.run(["git", *ident, "-C", str(src), "add", "-A"], check=True)
    subprocess.run(["git", *ident, "-C", str(src), "commit", "-qm", "seed"], check=True)
    return src


def head_of(repo: Path) -> str:
    """The commit *repo* is on, or "" if it is not a checkout."""
    proc = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def rewrite_upstream(src: Path) -> str:
    """Replace *src*'s history with a fresh root commit and return its sha.

    The shape of a filtered or re-created upstream: the same files, no commit
    in common with anything cloned from the old history. The new commit adds
    ``zimzilla/effort.py``, standing in for a command shipped after the
    rewrite — the thing an old install would never see.
    """
    ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(["git", "-C", str(src), "checkout", "-q", "--orphan", "rewritten"],
                   check=True)
    (src / "zimzilla").mkdir(exist_ok=True)
    (src / "zimzilla" / "effort.py").write_text("# shipped after the rewrite\n")
    subprocess.run(["git", *ident, "-C", str(src), "add", "-A"], check=True)
    subprocess.run(["git", *ident, "-C", str(src), "commit", "-qm", "rewritten"],
                   check=True)
    subprocess.run(["git", "-C", str(src), "branch", "-M", "rewritten", "main"],
                   check=True)
    return head_of(src)


# ---------------------------------------------------------------------------
# install.sh — the layout it lays down
# ---------------------------------------------------------------------------

def test_install_layout(td: Path) -> dict:
    home = td / "home"
    home.mkdir()
    src = make_source(td)
    env = base_env(home)
    env["ZIMZILLA_REPO"] = f"file://{src}"
    env["ZIMZILLA_SKIP_DEPS"] = "1"
    env["ZIMZILLA_SKIP_SETUP"] = "1"

    install_dir = home / ".local" / "share" / "zimzilla"
    bin_dir = home / ".local" / "bin"

    # Feed the script on stdin, exactly as `curl … | bash` would, to prove
    # nothing in it reads standard input.
    rc, out, err = run(["bash"], env=env, cwd=ROOT,
                       stdin=(ROOT / "install.sh").read_text())
    check("install: exits 0", rc == 0, err.strip()[-400:])
    check("install: clones the checkout", (install_dir / ".git").is_dir(),
          str(install_dir))
    check("install: lays the launcher on PATH",
          (bin_dir / "zimzilla").is_file(), str(bin_dir / "zimzilla"))
    check("install: the launcher is executable",
          os.access(bin_dir / "zimzilla", os.X_OK))

    shim = (bin_dir / "zimzilla").read_text()
    check("install: the shim pins ZIMZILLA_ROOT to the checkout",
          f'ZIMZILLA_ROOT="{install_dir}"' in shim
          or f"ZIMZILLA_ROOT={install_dir}" in shim, shim.strip())
    check("install: the shim execs the real launcher",
          f"{install_dir}/packaging/zimzilla" in shim, shim.strip())

    return {"home": home, "install_dir": install_dir, "bin_dir": bin_dir, "src": src}


def test_install_updates_a_rewritten_upstream(td: Path) -> None:
    """Re-running the installer onto a rewritten upstream must move the checkout.

    This is the failure the installer used to hide: a checkout cloned before the
    upstream history was rewritten shares no commit with it, so `pull --ff-only`
    aborts for ever. The old code warned, carried on, and printed "installed." —
    so an install stayed at the commit it was cloned at, missing every command
    shipped since, with no signal that the update had not happened.
    """
    base = td / "rewrite"
    base.mkdir()
    home = base / "home"
    home.mkdir()
    src = make_source(base)
    env = base_env(home)
    env["ZIMZILLA_REPO"] = f"file://{src}"
    env["ZIMZILLA_SKIP_DEPS"] = "1"
    env["ZIMZILLA_SKIP_SETUP"] = "1"
    install_dir = home / ".local" / "share" / "zimzilla"
    script = (ROOT / "install.sh").read_text()

    rc, out, err = run(["bash"], env=env, cwd=ROOT, stdin=script)
    check("rewrite: the first install lands",
          rc == 0 and (install_dir / ".git").is_dir(), err.strip()[-300:])
    before = head_of(install_dir)

    want = rewrite_upstream(src)

    rc, out, err = run(["bash"], env=env, cwd=ROOT, stdin=script)
    check("rewrite: re-running the installer exits 0", rc == 0, err.strip()[-400:])
    check("rewrite: the checkout moved onto the new history",
          head_of(install_dir) == want,
          f"{head_of(install_dir)[:8]} != {want[:8]}")
    check("rewrite: the module shipped after the rewrite is on disk",
          (install_dir / "zimzilla" / "effort.py").exists(),
          str(sorted(p.name for p in (install_dir / "zimzilla").iterdir()))
          if (install_dir / "zimzilla").is_dir() else "no package dir")
    check("rewrite: the abandoned head is kept in a ref",
          before in subprocess.run(
              ["git", "-C", str(install_dir), "for-each-ref",
               "--format=%(objectname)", "refs/zimzilla/"],
              capture_output=True, text=True).stdout)
    check("rewrite: the banner names the code it installed", want[:7] in out,
          out.strip()[-300:])


def test_install_leaves_local_edits_alone(td: Path) -> None:
    """A checkout with local edits is reported as not updated, and not touched."""
    base = td / "dirty"
    base.mkdir()
    home = base / "home"
    home.mkdir()
    src = make_source(base)
    env = base_env(home)
    env["ZIMZILLA_REPO"] = f"file://{src}"
    env["ZIMZILLA_SKIP_DEPS"] = "1"
    env["ZIMZILLA_SKIP_SETUP"] = "1"
    install_dir = home / ".local" / "share" / "zimzilla"
    script = (ROOT / "install.sh").read_text()

    rc, out, err = run(["bash"], env=env, cwd=ROOT, stdin=script)
    check("dirty: the first install lands", rc == 0, err.strip()[-300:])
    before = head_of(install_dir)

    # An edit to a tracked file — work a reset would destroy.
    (install_dir / "requirements.txt").write_text("# no deps in this test\n# mine\n")
    rewrite_upstream(src)

    rc, out, err = run(["bash"], env=env, cwd=ROOT, stdin=script)
    check("dirty: the installer still exits 0", rc == 0, err.strip()[-400:])
    check("dirty: HEAD is untouched", head_of(install_dir) == before)
    check("dirty: the edit survives",
          (install_dir / "requirements.txt").read_text().endswith("# mine\n"))
    check("dirty: the run says the install was not updated",
          "NOT updated" in out + err, (out + err).strip()[-400:])


# ---------------------------------------------------------------------------
# The launcher — which interpreter it picks
# ---------------------------------------------------------------------------

def fake_bundled_venv(install_dir: Path) -> Path:
    """A stand-in venv: a python that exists, plus a stamp so sync_deps no-ops.

    The python is the real system interpreter, so the dependency import check
    fails as it would on a fresh machine — which is the point: the failure
    message names the interpreter that was chosen.
    """
    venv_bin = install_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    real = shutil.which("python3")
    assert real is not None
    os.symlink(real, venv_bin / "python")

    req = install_dir / "requirements.txt"
    proc = subprocess.run(["sha256sum", str(req)], capture_output=True, text=True)
    if proc.returncode == 0:
        (install_dir / ".venv" / ".requirements.sha").write_text(
            proc.stdout.split()[0])
    return venv_bin / "python"


def test_launcher_prefers_bundled_venv(ctx: dict) -> None:
    install_dir, bin_dir = ctx["install_dir"], ctx["bin_dir"]
    launcher = install_dir / "packaging" / "zimzilla"
    if not launcher.exists():
        # A failed install should read as a failed check, not a traceback.
        check("launcher: the checkout was installed", False, str(launcher))
        return

    venv_py = fake_bundled_venv(install_dir)
    env = base_env(ctx["home"])

    # Through the installed shim — the way a user runs it.
    rc, out, err = run([str(bin_dir / "zimzilla"), "--version"], env=env, cwd=ctx["home"])
    check("launcher: the shim resolves the checkout's venv",
          str(venv_py) in err, err.strip()[-300:])
    check("launcher: fails closed on missing deps (exit 2)", rc == 2, f"rc={rc}")

    # The launcher directly, with no ZIMZILLA_ROOT and from an unrelated cwd —
    # it must derive the checkout as the parent of packaging/ on its own.
    rc, out, err = run([str(launcher), "--version"], env=env, cwd="/")
    check("launcher: derives the checkout from its own location",
          str(venv_py) in err, err.strip()[-300:])


def test_launcher_starts_without_a_key_or_a_proxy(td: Path) -> None:
    """An empty key must not stop the harness, and no proxy may be started.

    This is the fresh-install state: the profile exists but carries no token,
    because no key ships. The launcher used to fail closed on the missing
    credential, which left the operator unable to run the very command that sets
    one. It must exec the harness instead — and it must not start the retired
    :4001 proxy on the way.

    The profile is also the state an install updated by the launch-time
    self-update carries: setup.sh never ran, so it still names the proxy that
    is no longer installed. The launch has to move it to the direct route (and
    write that back) or the session comes up on an address nothing answers —
    which is what made an updated install look like it had lost commands.
    """
    root = td / "launcher-nokey"
    (root / "packaging").mkdir(parents=True)
    shutil.copy(ROOT / "packaging" / "zimzilla", root / "packaging" / "zimzilla")
    os.chmod(root / "packaging" / "zimzilla", 0o755)
    (root / "requirements.txt").write_text("# no deps in this test\n")

    venv_bin = root / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    args_log = td / "launcher-args.log"
    env_log = td / "launcher-env.log"
    proxy_marker = td / "proxy-started"
    py = venv_bin / "python"
    py.write_text(
        "#!/bin/sh\n"
        # The launcher's dependency probe is the only -c it runs.
        'if [ "$1" = "-c" ]; then exit 0; fi\n'
        f'printf "%s\\n" "$@" >> "{args_log}"\n'
        f'env | sort > "{env_log}"\n'
        "exit 0\n"
    )
    os.chmod(py, 0o755)
    proc = subprocess.run(["sha256sum", str(root / "requirements.txt")],
                          capture_output=True, text=True)
    if proc.returncode == 0:
        (root / ".venv" / ".requirements.sha").write_text(proc.stdout.split()[0])

    home = td / "launcher-nokey-home"
    home.mkdir()
    zhome = home / ".zimzilla"
    (zhome / "logfare").mkdir(parents=True)
    (zhome / "logfare" / "source").write_text(
        'export ANTHROPIC_BASE_URL="http://localhost:4001"\n'
        'export ANTHROPIC_AUTH_TOKEN=""\n'
        'export ANTHROPIC_MODEL="deepseek-v4.1-flash"\n'
        'export ANTHROPIC_API_KEY=""\n'
    )
    os.chmod(zhome / "logfare" / "source", 0o600)
    service = zhome / "logfare" / "start-litellm.sh"
    service.write_text(f'#!/bin/sh\necho started > "{proxy_marker}"\n')
    os.chmod(service, 0o755)

    env = base_env(home)
    env["ZIMZILLA_HOME"] = str(zhome)
    for var in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
                "ZIMZILLA_NO_PROXY", "ZIMZILLA_REQUIRE_PROXY", "ZIMZILLA_WITH_PROXY"):
        env.pop(var, None)

    rc, out, err = run([str(root / "packaging" / "zimzilla"), "--version"],
                       env=env, cwd="/")
    check("launcher/nokey: it reaches the harness (exit 0)", rc == 0,
          err.strip()[-400:])
    check("launcher/nokey: the harness was exec'd",
          args_log.is_file() and "-m\nzimzilla\n--version" in args_log.read_text(),
          args_log.read_text() if args_log.is_file() else "no args log")
    check("launcher/nokey: no proxy was started", not proxy_marker.exists(),
          str(proxy_marker))
    env_text = env_log.read_text() if env_log.is_file() else ""
    # There is no default upstream to migrate a retired proxy onto, so the
    # launcher warns and leaves the profile alone rather than rewriting it to
    # a host that does not exist.
    check("launcher/nokey: it warns about the retired proxy",
          "retired local proxy" in (out + err), (out + err).strip()[-300:])
    profile = zhome / "logfare" / "source"
    check("launcher/nokey: the profile is left as the operator wrote it",
          'http://localhost:4001' in profile.read_text(),
          profile.read_text())

    # An explicit proxy request is honoured: the profile is left alone and the
    # service manager is what the launch asks for.
    (zhome / "logfare" / "source").write_text(
        'export ANTHROPIC_BASE_URL="http://localhost:4001"\n'
        'export ANTHROPIC_AUTH_TOKEN=""\n'
    )
    proxy_marker.unlink(missing_ok=True)
    env_proxy = dict(env)
    env_proxy["ZIMZILLA_NO_PROXY"] = "0"
    env_log.unlink(missing_ok=True)
    rc, out, err = run([str(root / "packaging" / "zimzilla"), "--version"],
                       env=env_proxy, cwd="/")
    # An explicit proxy request with no proxy configured is still refused —
    # that is the fail-closed contract, and it is right: the harness would
    # otherwise use whatever ANTHROPIC_* the shell exports. What must not
    # happen is the launcher silently starting a proxy for a retired route.
    check("launcher/proxy: an explicit proxy request with no proxy is refused",
          rc != 0 and "profile not found" in err, err.strip()[-400:])
    check("launcher/proxy: it names the retired proxy first",
          "retired local proxy" in err, err.strip()[-400:])
    check("launcher/proxy: the profile on disk is untouched",
          'http://localhost:4001' in (zhome / "logfare" / "source").read_text())

    # No profile at all: still start, on the direct default.
    home2 = td / "launcher-noprofile-home"
    home2.mkdir()
    zhome2 = home2 / ".zimzilla"
    zhome2.mkdir()
    env2 = base_env(home2)
    env2["ZIMZILLA_HOME"] = str(zhome2)
    for var in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
                "ZIMZILLA_NO_PROXY", "ZIMZILLA_REQUIRE_PROXY", "ZIMZILLA_WITH_PROXY"):
        env2.pop(var, None)
    env_log.unlink(missing_ok=True)
    rc, out, err = run([str(root / "packaging" / "zimzilla"), "--version"],
                       env=env2, cwd="/")
    check("launcher/noprofile: it still reaches the harness", rc == 0,
          err.strip()[-400:])
    env_text = env_log.read_text() if env_log.is_file() else ""
    # No default upstream any more: the route stays unset so the harness shows
    # the first-run invitation instead of sending to a host nobody chose.
    check("launcher/noprofile: no route is invented",
          "ANTHROPIC_BASE_URL=" not in env_text,
          env_text[-300:])


def test_launcher_falls_back_to_path_python(td: Path) -> None:
    # A checkout with no bundled venv: the bring-your-own-venv layout. With no
    # VIRTUAL_ENV either, it must fall back to python3 on PATH.
    root = td / "byo"
    (root / "packaging").mkdir(parents=True)
    shutil.copy(ROOT / "packaging" / "zimzilla", root / "packaging" / "zimzilla")
    os.chmod(root / "packaging" / "zimzilla", 0o755)

    home = td / "home2"
    home.mkdir()
    env = base_env(home)
    rc, out, err = run([str(root / "packaging" / "zimzilla"), "--version"], env=env, cwd="/")
    path_py = shutil.which("python3")
    check("launcher: falls back to python3 on PATH",
          path_py is not None and path_py in err, err.strip()[-300:])


def test_setup_installs_without_a_key_and_without_prompting(td: Path) -> None:
    """A fresh install must neither stop to ask for a key nor invent one.

    The install path is `curl … | bash` and then `zimzilla`, so a prompt for a
    third-party signup in the middle of that is friction worth avoiding. But the
    other half matters just as much: no credential ships in the tree, because a
    key committed to a public repository is spendable by anyone and cannot be
    unpublished. setup.sh therefore installs the route, writes a profile with no
    token in it, and says where a key goes — with no terminal attached.

    Run in a throwaway HOME with stdin closed. Every network step is stubbed
    (the proxy is never started, nothing is fetched): what is asserted is the
    credential decision, not a route.
    """
    home = td / "home-setup"
    home.mkdir()
    zhome = home / ".zimzilla"
    checkout = td / "checkout"
    checkout.mkdir()
    shutil.copy(ROOT / "requirements.txt", checkout / "requirements.txt")
    shutil.copy(ROOT / "setup.sh", checkout / "setup.sh")
    os.chmod(checkout / "setup.sh", 0o755)
    # setup.sh refuses to configure a proxy for an interpreter that cannot run
    # the harness, so the checkout needs a venv whose python really has the
    # dependencies. A shim that execs the interpreter running this test does
    # that without building a venv or touching the network. A symlink will not
    # do: a bare symlink has no pyvenv.cfg, so sys.prefix stays /usr and the
    # dependencies are not on the path.
    venv_bin = checkout / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    shim = venv_bin / "python"
    # setup.sh's dependency probe is the only -c it runs; answer it and exec
    # the real interpreter for everything else. A real interpreter alone is not
    # enough: the test pins HOME to a temp dir, so the operator's
    # ~/.local/lib/python3.x/site-packages is off sys.path and the probe fails
    # for a reason that has nothing to do with setup.sh.
    shim.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then exit 0; fi\n'
        f'exec "{sys.executable}" "$@"\n')
    os.chmod(shim, 0o755)

    env = base_env(home)
    env["ZIMZILLA_HOME"] = str(zhome)
    env["ZIMZILLA_ROOT"] = str(checkout)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_BASE_URL", None)
    env.pop("OPENAI_BASE_URL", None)
    # Hermetic: no network, and nothing slow. A `curl` that always fails stops
    # the pagekite download and makes the route probe read as "nothing
    # answering" — both are warnings, so the script still exits 0.
    stubs = td / "stubs"
    stubs.mkdir()
    (stubs / "curl").write_text("#!/bin/sh\nexit 1\n")
    for stub in stubs.iterdir():
        os.chmod(stub, 0o755)
    env["PATH"] = f"{stubs}:/usr/bin:/bin"

    proc = subprocess.run(
        ["bash", str(checkout / "setup.sh")],
        cwd=str(checkout), env=env,
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )
    combined = proc.stdout + proc.stderr
    check("setup: finishes with no terminal and no prompt", proc.returncode == 0,
          combined.strip()[-400:])
    check("setup: never asks for a key",
          "Paste your" not in combined and "key:" not in combined,
          combined.strip()[-400:])

    # There is no default upstream, so setup.sh must not invent a route. It
    # reports that none is set and names the commands that set one.
    check("setup: it does not write a route of its own",
          not (zhome / "logfare" / "source").exists(),
          str(sorted(p.name for p in zhome.iterdir())) if zhome.is_dir() else "no home")
    check("setup: it says no route is configured",
          "No route configured" in combined, combined.strip()[-400:])
    check("setup: it names the commands that set one",
          "/zim-source" in combined and "/openai-endpoint" in combined,
          combined.strip()[-400:])
    check("setup: no proxy is installed or started",
          "Starting the proxy" not in combined
          and "Checking the LiteLLM proxy" not in combined,
          combined.strip()[-400:])
    check("setup: it reports no route at the end",
          "none set up yet" in combined, combined.strip()[-400:])


def test_setup_retires_an_old_logfare_install(td: Path) -> None:
    """An older Logfare install is cleaned up, not migrated onto a dead host.

    The route used to be a LiteLLM proxy on :4001. Logfare is retired, so there
    is no replacement route to move the profile to — setup.sh removes the proxy
    files, warns that the profile names a dead port, and clears a
    `current-source` that would pin the session to a module that no longer
    exists. The profile itself is left as the operator wrote it.
    """
    home = td / "home-logfare"
    home.mkdir()
    zhome = home / ".zimzilla"
    checkout = td / "checkout-logfare"
    checkout.mkdir()
    shutil.copy(ROOT / "requirements.txt", checkout / "requirements.txt")
    shutil.copy(ROOT / "setup.sh", checkout / "setup.sh")
    os.chmod(checkout / "setup.sh", 0o755)

    venv_bin = checkout / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    shim = venv_bin / "python"
    # setup.sh's dependency probe is the only -c it runs; answer it and exec
    # the real interpreter for everything else. A real interpreter alone is not
    # enough: the test pins HOME to a temp dir, so the operator's
    # ~/.local/lib/python3.x/site-packages is off sys.path and the probe fails
    # for a reason that has nothing to do with setup.sh.
    shim.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ]; then exit 0; fi\n'
        f'exec "{sys.executable}" "$@"\n')
    os.chmod(shim, 0o755)

    # The install as it was: a :4001 profile, the proxy it started, and a
    # remembered selection of the retired source.
    lf = zhome / "logfare"
    lf.mkdir(parents=True)
    old = (
        'export ANTHROPIC_BASE_URL="http://localhost:4001"\n'
        'export ANTHROPIC_AUTH_TOKEN="lfu_test_key_1234567890"\n'
        'export ANTHROPIC_MODEL="deepseek-v4.1-flash"\n'
        'export ANTHROPIC_API_KEY=""\n'
        'export MODEL_QWEN="qwen-3.8-27b"\n'
    )
    (lf / "source").write_text(old)
    os.chmod(lf / "source", 0o600)
    (lf / "start-litellm.sh").write_text("#!/bin/sh\n")
    (lf / "litellm-config.yaml").write_text("model_list: []\n")
    (zhome / "current-source").write_text("logfare\n")

    env = base_env(home)
    env["ZIMZILLA_HOME"] = str(zhome)
    env["ZIMZILLA_ROOT"] = str(checkout)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_BASE_URL", None)
    env.pop("OPENAI_BASE_URL", None)
    stubs = td / "stubs-logfare"
    stubs.mkdir()
    (stubs / "curl").write_text("#!/bin/sh\nexit 1\n")
    for stub in stubs.iterdir():
        os.chmod(stub, 0o755)
    env["PATH"] = f"{stubs}:/usr/bin:/bin"

    proc = subprocess.run(
        ["bash", str(checkout / "setup.sh")],
        cwd=str(checkout), env=env,
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )
    combined = proc.stdout + proc.stderr
    check("setup/logfare: finishes", proc.returncode == 0,
          combined.strip()[-400:])

    check("setup/logfare: the retired proxy files are gone",
          not (lf / "start-litellm.sh").exists()
          and not (lf / "litellm-config.yaml").exists(),
          str(sorted(p.name for p in lf.iterdir())))
    check("setup/logfare: it warns the profile names a dead port",
          "retired local proxy" in combined, combined.strip()[-400:])
    check("setup/logfare: the profile is left as the operator wrote it",
          (lf / "source").read_text() == old, (lf / "source").read_text()[:200])
    check("setup/logfare: the retired selection is cleared",
          not (zhome / "current-source").exists(),
          (zhome / "current-source").read_text()
          if (zhome / "current-source").exists() else "gone")
    check("setup/logfare: no proxy is started",
          "Starting the proxy" not in combined, combined.strip()[-400:])


def main() -> int:
    with tempfile.TemporaryDirectory() as td_str:
        td = Path(td_str)
        ctx = test_install_layout(td)
        test_install_updates_a_rewritten_upstream(td)
        test_install_leaves_local_edits_alone(td)
        test_launcher_prefers_bundled_venv(ctx)
        test_launcher_starts_without_a_key_or_a_proxy(td)
        test_launcher_falls_back_to_path_python(td)
        test_setup_installs_without_a_key_and_without_prompting(td)
        test_setup_retires_an_old_logfare_install(td)

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} passed")
    for name, ok, extra in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  {extra}" if not ok and extra else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env bash
# setup.sh — prepare a ZimZilla install.
#
#   ./setup.sh
#
# There is no default upstream. This script installs the harness, retires the
# proxy files older installs left behind, and reports which route a launch will
# open on — the best-ranked source that has a key. It does not write a route of
# its own: picking one is `/zim-source` or `/openai-endpoint` in the TUI, and a
# fresh install is meant to say so rather than send to a host nobody chose.
#
# It never prompts. A credential committed to this repository is not a
# credential — it is a public budget that anyone can spend, and it cannot be
# taken back out of the history of everyone who cloned it. So none ships.
#
# The venv is the user's own: activate it, `pip install -r requirements.txt`,
# then run this. Idempotent. The key is never echoed back and never leaves this
# machine.

set -euo pipefail

SELF="$(cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ZIMZILLA_HOME="${ZIMZILLA_HOME:-$HOME/.zimzilla}"
# The retired Logfare profile directory. Kept as a name so the cleanup below
# can find and remove what an older install left there.
LOG_DIR="$ZIMZILLA_HOME/logfare"
DEFAULT_MODEL="deepseek-v4.1-flash"

# The interpreter that carries ZimZilla's dependencies.
#
# Prefer the checkout's own venv — the one install.sh builds — so `./setup.sh`
# works with no activation after a global install. Then an activated venv
# ($VIRTUAL_ENV), then a python3 on PATH. This script never creates a venv.
# Resolve this script's directory without `readlink -f`: GNU's -f is not on
# macOS (BSD readlink has no -f), so symlinks are followed by hand.
_self_path="${BASH_SOURCE[0]}"
while [[ -L "$_self_path" ]]; do
  _self_link_dir="$(cd -- "$(dirname "$_self_path")" && pwd -P)"
  _self_path="$(readlink "$_self_path")"
  [[ "$_self_path" == /* ]] || _self_path="$_self_link_dir/$_self_path"
done
_self_dir="$(cd -- "$(dirname "$_self_path")" && pwd -P)"
_root="${ZIMZILLA_ROOT:-$_self_dir}"
if [[ -x "$_root/.venv/bin/python" ]]; then
  PY="$_root/.venv/bin/python"
elif [[ -n "${VIRTUAL_ENV:-}" && -x "$VIRTUAL_ENV/bin/python" ]]; then
  PY="$VIRTUAL_ENV/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  PY=""
fi

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
step() { printf '\n\033[36m▸\033[0m \033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✔\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m⚠\033[0m %s\n' "$*" >&2; }
die()  { printf '\n\033[31m✖ %s\033[0m\n' "$*" >&2; exit 1; }
# A command the user should run by hand. stderr, like the warnings around it.
note() { printf '      \033[36m%s\033[0m\n' "$*" >&2; }

bold "╭──────────────────────────────────────────────╮"
bold "│  ZIMZILLA · setup                         │"
bold "╰──────────────────────────────────────────────╯"

[[ -n "$PY" ]] || die "no python3 on PATH — create a venv, activate it, then: pip install -r requirements.txt"
command -v curl >/dev/null 2>&1 || die "curl is required."

# The harness must be runnable by this interpreter, or this script would wire
# up a proxy for something that cannot start.
#
# Check the THIRD-PARTY dependencies, not `import zimzilla`: zimzilla is
# imported from the checkout itself (see PYTHONPATH below), so `import zimzilla`
# would succeed from the source tree even in a bare venv with nothing
# installed — passing the check that exists to catch exactly that. The deps are
# what the user's `pip install -r requirements.txt` actually provides.
if ! ( cd / && "$PY" -c 'import anthropic, textual, rich, yaml' ) >/dev/null 2>&1; then
  printf '\n\033[31m✖ ZimZilla dependencies are not installed for %s\033[0m\n\n' "$PY" >&2
  printf '  Activate your venv and install them, then re-run ./setup.sh:\n\n' >&2
  note "python3 -m venv .venv && source .venv/bin/activate"
  note "pip install -r requirements.txt"
  printf '\n' >&2
  exit 1
fi

# --- 1. retire what older installs left behind ------------------------------
#
# Logfare and Token Juice are gone, and their local proxies with them. A
# profile written by an older install still points at :4001 or :4000, where
# nothing answers. There is no replacement route to move it to — the harness
# has no default upstream — so the honest thing is to say so and let the
# operator pick one. The profile is left untouched: rewriting it to a host that
# does not exist would be the same bug in a new place.

step "Checking for retired routes"

for _retired in logfare tokenjuice flex tryflama; do
  _dir="$ZIMZILLA_HOME/$_retired"
  [[ -d "$_dir" ]] || continue
  for _stale in start-litellm.sh litellm-config.yaml; do
    if [[ -f "$_dir/$_stale" ]]; then
      rm -f "$_dir/$_stale"
      ok "removed the retired $_retired proxy file: $_stale"
    fi
  done
  if [[ -f "$_dir/source" ]] \
     && grep -qE '^export ANTHROPIC_BASE_URL=.*(localhost|127\.0\.0\.1):[0-9]+' \
          "$_dir/source" 2>/dev/null; then
    warn "$_dir/source names a retired local proxy — nothing answers there"
    note "pick a route with /zim-source or /openai-endpoint"
  fi
done

# A `current-source` naming a retired upstream would pin the session to a route
# whose module no longer exists. Clear it so the launch falls through to the
# ranking rather than to nothing.
if [[ -f "$ZIMZILLA_HOME/current-source" ]]; then
  _cur="$(tr -d '[:space:]' < "$ZIMZILLA_HOME/current-source")"
  case "$_cur" in
    logfare|tokenjuice|flex|tryflama)
      rm -f "$ZIMZILLA_HOME/current-source"
      ok "cleared the retired selection: $_cur"
      ;;
  esac
fi

# --- 3. retire the Logfare proxy files ---------------------------------------

step "Checking the route files"

# These are shipped artifacts, not user config: the catalogs and managers are
# maintained in packaging/ and an install has to track them. Copying only when
# the file is *missing* left every existing install frozen at whatever it first
# received — so a fix in packaging/ never reached the copy that actually runs.
# Sync on content instead, but keep a .bak of any locally-edited copy rather
# than silently overwriting someone's work.
sync_shipped() {
  local src="$1" dst="$2" mode="${3:-}"
  if [[ ! -f "$src" ]]; then
    warn "missing from packaging/: $(basename "$src") — leaving $dst alone"
    return 0
  fi
  if [[ ! -f "$dst" ]]; then
    cp -f "$src" "$dst"; [[ -n "$mode" ]] && chmod "$mode" "$dst"
    ok "installed $(basename "$dst")"
  elif cmp -s "$src" "$dst"; then
    [[ -n "$mode" ]] && chmod "$mode" "$dst"
    ok "$(basename "$dst") up to date"
  else
    cp -f "$dst" "$dst.bak"
    cp -f "$src" "$dst"; [[ -n "$mode" ]] && chmod "$mode" "$dst"
    warn "$(basename "$dst") updated — previous copy kept at $dst.bak"
  fi
}

# The IteraCompute route is a local proxy: its own port,
# profile and manager. This step lays the files down and seeds a profile only
# when a key can be found — it does not start anything, and the route is used on
# demand via /zim-iteracompute.
#
# IteraCompute serves the OpenAI protocol only, so the proxy is not optional:
# a session pointed straight at the upstream 404s every turn. No credential
# ships in the tree, and none could — the key is per-account. The route is
# seeded from an existing ~/.zimzilla profile (left alone) or a
# $ANTHROPIC_AUTH_TOKEN that looks like an IteraCompute key; with neither it is
# not discovered, and `/zim-iteracompute` says to run /iteracompute-api-setup
# rather than failing later at request time.
IC_DIR="$ZIMZILLA_HOME/iteracompute"
if [[ -d "$SELF/packaging/iteracompute" ]]; then
  mkdir -p "$IC_DIR"
  sync_shipped "$SELF/packaging/iteracompute/litellm-config.yaml" "$IC_DIR/litellm-config.yaml"
  sync_shipped "$SELF/packaging/iteracompute/start-litellm.sh"    "$IC_DIR/start-litellm.sh" 755

  if [[ -f "$IC_DIR/source" ]]; then
    ok "iteracompute profile in place ($IC_DIR/source)"
  elif [[ -n "${ANTHROPIC_AUTH_TOKEN:-}" \
          && "${ANTHROPIC_BASE_URL:-}" == *"iteracompute"* ]]; then
    # Only when the environment is ALREADY aimed at IteraCompute: a bare token
    # in the shell is far more likely to be Logfare's, and seeding this route
    # with another provider's key would fail at request time with a 401 the
    # operator has no reason to connect to this file.
    (
      umask 077
      {
        printf '# ZimZilla — IteraCompute profile (generated by setup.sh)\n'
        printf '# Treat this file as a credential. Never commit it.\n\n'
        printf 'export ANTHROPIC_BASE_URL="http://localhost:4002"\n'
        printf 'export ANTHROPIC_AUTH_TOKEN="%s"\n' "$ANTHROPIC_AUTH_TOKEN"
        printf 'export ANTHROPIC_MODEL="qwen/qwen3.8-27b"\n'
        printf 'export ANTHROPIC_API_KEY=""\n'
      } > "$IC_DIR/source"
    )
    chmod 600 "$IC_DIR/source"
    ok "iteracompute profile written from \$ANTHROPIC_AUTH_TOKEN"
  else
    note "to enable /zim-iteracompute, set your key in the TUI:"
    note "  /iteracompute-api-setup <key>"
    note "  (the free tier is 30M tokens per UTC month on qwen/qwen3.8-27b)"
  fi
  ok "installed iteracompute route (:4002)"
else
  warn "no iteracompute packaging — /zim-iteracompute will be unavailable"
fi

# The InfronAI route is the same shape as IteraCompute's, one port over: its own
# port, profile and manager. Files are laid down here; nothing is started, and
# the route is used on demand via /zim-infronai.
#
# InfronAI does serve the Anthropic protocol natively, but its free models are
# `openai`-endpoint only in the catalog, so the proxy is not optional for the
# free tier. No credential ships in the tree, and none could — the key is
# per-account, and a free account still needs a $5 balance. The route is seeded
# from a $ANTHROPIC_AUTH_TOKEN only when the environment is already aimed at
# InfronAI; with neither that nor an existing profile it is not discovered, and
# `/zim-infronai` names /infronai-api-setup rather than failing at request time.
INFRON_DIR="$ZIMZILLA_HOME/infronai"
if [[ -d "$SELF/packaging/infronai" ]]; then
  mkdir -p "$INFRON_DIR"
  sync_shipped "$SELF/packaging/infronai/litellm-config.yaml" "$INFRON_DIR/litellm-config.yaml"
  sync_shipped "$SELF/packaging/infronai/start-litellm.sh"    "$INFRON_DIR/start-litellm.sh" 755

  if [[ -f "$INFRON_DIR/source" ]]; then
    ok "infronai profile in place ($INFRON_DIR/source)"
  elif [[ -n "${ANTHROPIC_AUTH_TOKEN:-}" \
          && "${ANTHROPIC_BASE_URL:-}" == *"infron"* ]]; then
    # Only when the environment is ALREADY aimed at InfronAI: a bare token in
    # the shell is far more likely to be Logfare's, and seeding this route with
    # another provider's key would fail at request time with a 401 the operator
    # has no reason to connect to this file.
    (
      umask 077
      {
        printf '# ZimZilla — InfronAI profile (generated by setup.sh)\n'
        printf '# Treat this file as a credential. Never commit it.\n\n'
        printf 'export ANTHROPIC_BASE_URL="http://localhost:4003"\n'
        printf 'export ANTHROPIC_AUTH_TOKEN="%s"\n' "$ANTHROPIC_AUTH_TOKEN"
        printf 'export ANTHROPIC_MODEL="deepseek/deepseek-v4.1-flash:free"\n'
        printf 'export ANTHROPIC_API_KEY=""\n'
      } > "$INFRON_DIR/source"
    )
    chmod 600 "$INFRON_DIR/source"
    ok "infronai profile written from \$ANTHROPIC_AUTH_TOKEN"
  else
    note "to enable /zim-infronai, set your key in the TUI:"
    note "  /infronai-api-setup <key>"
    note "  (free models need a \$5 balance; 1000 requests/day across all of them)"
  fi
  ok "installed infronai route (:4003)"
else
  warn "no infronai packaging — /zim-infronai will be unavailable"
fi

# The doctrine file zim mode follows. Installed into ZIMZILLA_HOME so that
# `zimzilla --mode zim` works from ANY directory: without a copy here, a session
# opened in an unrelated project finds no AGENTS.md and silently falls back to
# the default prompt. A project's own AGENTS.md still wins — the workdir is
# searched first — so this is a fallback, not an override.
#
# Synced on content like the proxy files, but a locally-edited copy is kept as
# .bak rather than overwritten silently: the operator may have tuned their
# doctrine, and that is the one file here that is genuinely theirs.
if [[ -f "$SELF/AGENTS.md" ]]; then
  sync_shipped "$SELF/AGENTS.md" "$ZIMZILLA_HOME/AGENTS.md"
else
  warn "no AGENTS.md in the checkout — zim mode will fall back to the default prompt"
fi

# --- 3b. pagekite (worldwide /phish forwarder) -------------------------------

step "Checking PageKite"
PK_DIR="$ZIMZILLA_HOME/pagekite"
mkdir -p "$PK_DIR"
if [[ -f "$SELF/packaging/pagekite/pagekite.py" ]]; then
  sync_shipped "$SELF/packaging/pagekite/pagekite.py" "$PK_DIR/pagekite.py" 755
else
  printf '  downloading pagekite.py...\n'
  if curl -fsSL -o "$PK_DIR/pagekite.py" https://pagekite.net/pk/pagekite.py; then
    chmod 755 "$PK_DIR/pagekite.py"
    ok "downloaded $PK_DIR/pagekite.py"
  else
    warn "could not download pagekite.py — /phish will fall back to cloudflared/ngrok"
  fi
fi
if [[ ! -f "$ZIMZILLA_HOME/pagekite.name" ]]; then
  warn "no kite name at $ZIMZILLA_HOME/pagekite.name"
  warn "write your kite (e.g. zim.pagekite.me) there, or export PAGEKITE_NAME."
  warn "first-time signup:  $PK_DIR/pagekite.py --signup"
else
  ok "kite name: $(tr -d '[:space:]' < "$ZIMZILLA_HOME/pagekite.name")"
fi

# --- 4. verify the configured route ------------------------------------------
#
# There is no default upstream to probe. If the operator has a route in the
# environment, prove it works; otherwise say plainly that none is set and where
# to set one. A live round-trip is the only thing that proves a key works.

if [[ -z "${ANTHROPIC_BASE_URL:-}" && -z "${OPENAI_BASE_URL:-}" ]]; then
  step "No route configured"
  note "the harness will open and show the first-run invitation"
  note "pick a route with /zim-source, or bring your own:"
  note "  /openai-endpoint <base-url> <model-name> <api-key>"
elif [[ -z "${ANTHROPIC_AUTH_TOKEN:-}${ANTHROPIC_API_KEY:-}${OPENAI_API_KEY:-}" ]]; then
  step "Skipping the route check"
  warn "a route is set but no key is in the environment"
  note "set one with the matching /zim-* command in the TUI"
else
  step "Verifying the configured route"
  _probe_base="${ANTHROPIC_BASE_URL:-${OPENAI_BASE_URL:-}}"
  _probe_key="${ANTHROPIC_AUTH_TOKEN:-${ANTHROPIC_API_KEY:-${OPENAI_API_KEY:-}}}"
  PROBE_FILE="$(mktemp "${TMPDIR:-/tmp}/zimzilla-probe.XXXXXX")"
  BODY='{"model":"'"${ANTHROPIC_MODEL:-$DEFAULT_MODEL}"'","max_tokens":8,"messages":[{"role":"user","content":"say ok"}]}'
  probe() {
    curl -s -o "$PROBE_FILE" -w '%{http_code}' \
      -X POST "${_probe_base%/}/chat/completions" \
      -H "content-type: application/json" \
      -H "authorization: Bearer $_probe_key" \
      --max-time 30 -d "$BODY" || true
  }
  CODE="$(probe)"
  if [[ "$CODE" != "200" ]]; then
    printf '  upstream busy (HTTP %s) — retrying once...\n' "$CODE"
    sleep 3
    CODE="$(probe)"
  fi
  if [[ "$CODE" == "200" ]]; then
    ok "live request to $_probe_base succeeded"
  else
    warn "live request returned HTTP $CODE"
    warn "either the key is wrong or the upstream is down right now:"
    head -c 300 "$PROBE_FILE" 2>/dev/null || true
    printf '\n'
  fi
  rm -f "$PROBE_FILE"
fi

# --- done --------------------------------------------------------------------

# Which route a launch will actually open on: the launcher ranks the sources
# that have a key (see LAUNCH_ORDER in zimzilla/sources.py). Naming a route
# unconditionally was the old mistake — it named a route the session might
# never use.
_launch_route=""
for _candidate in nvidia deepai kenari gemini wandb inferx inferbase \
                  dashpacket crownllm numes respan unorouter unrestricted \
                  aihubmix beatapi coarena moonmath openrouter tokenharbour \
                  iteracompute infronai; do
  _cand_profile="$ZIMZILLA_HOME/$_candidate/source"
  [[ -r "$_cand_profile" ]] || continue
  if grep -qiE '^export ANTHROPIC_AUTH_TOKEN=.*(REPLACE_ME|your_key|changeme|example)' \
       "$_cand_profile" 2>/dev/null; then
    continue
  fi
  _launch_route="$_candidate"
  break
done

printf '\n'
bold "╭──────────────────────────────────────────────╮"
bold "│  setup complete.                             │"
bold "╰──────────────────────────────────────────────╯"
printf '\n'
printf '    \033[36mzimzilla\033[0m                 # launch (direct, no proxy)\n'
printf '    \033[36mzimzilla -C ~/proj\033[0m       # run against another directory\n'
printf '    \033[36mzimzilla --mode zim\033[0m      # full auto, follows AGENTS.md\n\n'
if [[ -n "$_launch_route" ]]; then
  printf '  Route:  %s (the best-ranked source with a key)\n' "$_launch_route"
  printf '  Switch: /zim-source lists them all; /zim-<name> picks one\n\n'
else
  printf '  Route:  none set up yet — the harness opens and says so\n'
  printf '  Pick:   /zim-source lists them all; /zim-<name> picks one\n'
  printf '          or /openai-endpoint <base-url> <model> <key>\n\n'
fi

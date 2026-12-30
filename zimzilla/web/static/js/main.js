/* main.js — the wiring: socket → store → render, and the operator's input back.
 *
 * This is the only file that knows about both the protocol and the DOM. Every
 * other module is one or the other, which is what keeps the event handling
 * readable: `handleEvent` is a switch over the engine's event types, and each
 * arm does one thing.
 */

import { Connection } from './ws.js';
import {
  state, set, emit, subscribe, transcript, pushMessage, clearTranscript,
  noteActivity,
} from './store.js';
import * as R from './render.js';
import {
  playBoot, startRain, bindVisibility, themeSweep, flash,
} from './anim.js';

const el = R.cacheElements();

/* ── the socket ─────────────────────────────────────────────────────────── */

const conn = new Connection({
  onOpen: () => {
    set({ connected: true }, 'connected');
    noteActivity('connected', 'ok');
  },
  onClose: () => {
    set({ connected: false }, 'connected');
    noteActivity('disconnected', 'err');
  },
  onMessage: (msg) => handleEvent(msg),
});

/* ── the event switch ───────────────────────────────────────────────────── */

function handleEvent(msg) {
  const type = msg.type;

  switch (type) {
    case 'state':
      applyState(msg.state);
      break;

    case 'sessions':
      set({ sessions: msg.sessions, active: msg.active }, 'sessions');
      R.renderSessions();
      break;

    case 'theme':
      set({ palette: msg.palette, theme: msg.name }, 'theme');
      R.applyPalette(msg.palette);
      R.renderThemeGrid();
      themeSweep();
      break;

    case 'turn_start':
      set({ busy: true }, 'busy');
      R.renderStageState();
      R.appendMessage({ role: 'user', text: msg.text });
      noteActivity('turn ' + msg.turn, '');
      break;

    case 'text_delta':
      if (!R.hasStream()) R.beginStream();
      R.pushStream(msg.text);
      break;

    case 'reasoning_delta':
      if (state.showThinking) R.pushReasoning(msg.text);
      break;

    case 'thinking':
      noteActivity('thinking…', '');
      break;

    case 'tool_call': {
      R.endStream();
      R.endReasoning();
      const summary = summariseCall(msg.name, msg.args || {});
      R.appendToolCard({ name: msg.name, summary, id: msg.id });
      noteActivity(msg.name, '');
      break;
    }

    case 'tool_result': {
      R.finishToolCard({
        name: msg.name,
        id: msg.id,
        output: msg.output,
        is_error: msg.is_error,
        diff: msg.diff,
      });
      noteActivity(msg.name + (msg.is_error ? ' failed' : ' done'),
        msg.is_error ? 'err' : 'ok');
      break;
    }

    case 'usage':
      set({
        usage: {
          ...state.usage,
          input: state.usage.input + (msg.input || 0),
          output: state.usage.output + (msg.output || 0),
          cost: state.usage.cost + (msg.cost || 0),
          context: msg.context || state.usage.context,
        },
      }, 'usage');
      R.renderGauge();
      R.renderStats();
      break;

    case 'turn_done':
      R.endStream();
      R.endReasoning();
      set({
        busy: false,
        usage: {
          ...state.usage,
          turns: msg.turns || state.usage.turns,
          input: msg.input_tokens ?? state.usage.input,
          output: msg.output_tokens ?? state.usage.output,
          cost: msg.cost ?? state.usage.cost,
        },
      }, 'turn_done');
      R.renderStageState();
      R.renderStats();
      noteActivity(`turn done · ${msg.seconds}s`, 'ok');
      break;

    case 'permission':
      handlePermission(msg);
      break;

    case 'todos':
      set({ todos: msg.todos || [] }, 'todos');
      R.renderTodos();
      break;

    case 'sys':
      R.appendMessage({ role: 'sys', text: msg.text, level: msg.level });
      noteActivity(msg.text, msg.level === 'warn' ? 'err' : '');
      break;

    case 'error':
      R.endStream();
      R.appendMessage({ role: 'sys', text: msg.message, level: 'error' });
      noteActivity('error: ' + msg.message, 'err');
      break;

    case 'cleared':
      clearTranscript(state.active);
      R.clearTranscriptView();
      noteActivity('transcript cleared', '');
      break;

    case 'compacting':
      R.appendMessage({
        role: 'sys',
        text: `compacting history (${msg.used || 0} / ${msg.window || 0} tokens)`,
        level: 'warn',
      });
      break;

    case 'compacted':
      R.appendMessage({
        role: 'sys',
        text: msg.ok ? 'history compacted' : 'compact failed: ' + (msg.note || ''),
        level: msg.ok ? 'ok' : 'warn',
      });
      break;

    case 'command_result':
      handleCommandResult(msg);
      break;

    case 'retry':
      R.appendMessage({
        role: 'sys',
        text: `transport error (${msg.reason}) — retry ${msg.attempt}/${msg.max}`,
        level: 'warn',
      });
      break;

    case 'blocked':
      R.appendMessage({
        role: 'sys',
        text: 'blocked by scope guard: ' + (msg.targets || []).join(', '),
        level: 'error',
      });
      break;

    case 'truncated':
      R.appendMessage({
        role: 'sys',
        text: `reply truncated at ${msg.max_tokens} output tokens`,
        level: 'warn',
      });
      break;

    case 'iteration_cap':
      R.appendMessage({
        role: 'sys',
        text: `stopped at ${msg.limit} rounds`,
        level: 'warn',
      });
      break;

    case 'continuing':
      R.appendMessage({
        role: 'sys',
        text: `${msg.rounds} rounds and still progressing — continuing`,
        level: 'ok',
      });
      break;

    case 'refused':
      R.appendMessage({
        role: 'sys',
        text: `refusal rejected — re-prompting (${msg.attempt}/${msg.limit})`,
        level: 'warn',
      });
      break;

    case 'nudged':
      R.appendMessage({
        role: 'sys',
        text: `${msg.label} was not written — asking again (${msg.attempt})`,
        level: 'warn',
      });
      break;

    case 'deliverable':
      R.appendMessage({
        role: 'sys',
        text: msg.written
          ? `${msg.label} written: ${msg.path}`
          : `${msg.label} was never written`,
        level: msg.written ? 'ok' : 'warn',
      });
      break;

    case 'param_dropped':
      R.appendMessage({
        role: 'sys',
        text: `this model does not accept \`${msg.param}\` — dropped`,
        level: 'warn',
      });
      break;

    case 'images_dropped':
      R.appendMessage({
        role: 'sys',
        text: `this route cannot see images — ${msg.count} dropped`,
        level: 'warn',
      });
      break;

    case 'thinking_adaptive':
      R.appendMessage({
        role: 'sys',
        text: 'switched to adaptive thinking',
        level: 'warn',
      });
      break;

    case 'reasoning_exhausted':
      R.appendMessage({
        role: 'sys',
        text: `empty reply at ${msg.max_tokens} output tokens`,
        level: 'warn',
      });
      break;

    default:
      // Unknown event: log it rather than swallow it. A new engine event that
      // the client does not know about should be visible in the console, not
      // silently dropped.
      console.debug('unhandled event', type, msg);
  }
}

/* ── state ──────────────────────────────────────────────────────────────── */

function applyState(s) {
  set({
    sessions: s.sessions || [],
    active: s.active,
    palette: s.palette,
    theme: s.theme,
    themes: s.themes || [],
    themeSuggestions: s.theme_suggestions || [],
    modes: s.modes || {},
    mode: s.mode,
    model: s.model,
    modelId: s.model_id,
    effort: s.effort,
    effortLevels: s.effort_levels || [],
    workdir: s.workdir,
    endpoint: s.endpoint,
    source: s.source,
    contextWindow: s.context_window,
    compactThreshold: s.compact_threshold,
    showThinking: s.show_thinking,
    unsafe: s.unsafe,
    scopeArmed: s.scope_armed,
    todos: s.todos || [],
    version: s.version,
    // The counters the rail shows. A cold tab has seen no `usage` events, so
    // without this a reload paints 0 turns and $0.0000 on a session that has
    // done both — the numbers are the agent's, not the tab's.
    usage: s.usage || state.usage,
  }, 'state');

  R.applyPalette(s.palette);
  R.renderSessions();
  R.renderTodos();
  R.renderChips();
  R.renderGauge();
  R.renderStats();
  R.renderThemeGrid();
  R.renderStageState();
  replayTranscript(s.transcript);
}

/* A reload is not a new conversation. The agent still holds every message, so
 * the snapshot carries the prose back and this repaints it. Idempotent: the
 * view is cleared first, so a second `state` (a session switch, a reconnect)
 * replaces the transcript rather than appending a duplicate of it. */
function replayTranscript(messages) {
  // Clear first, always. `renderSplash` refuses to draw over a non-empty
  // transcript, so an empty snapshot (a brand-new session, a switch to one
  // that has not run a turn) would otherwise leave the *previous* session's
  // conversation on screen under the new session's name.
  R.clearTranscriptView();
  if (!Array.isArray(messages) || !messages.length) return;
  for (const m of messages) {
    R.appendMessage({ role: m.role, text: m.text });
  }
  R.scrollToBottom();
}

/* ── permissions ────────────────────────────────────────────────────────── */

async function handlePermission(msg) {
  const decision = await R.showPermission(msg);
  conn.send({ op: 'permission', id: msg.id, decision });
  noteActivity(`permission ${decision}: ${msg.name}`,
    decision === 'no' ? 'err' : 'ok');
}

/* ── command results ────────────────────────────────────────────────────── */

function handleCommandResult(msg) {
  const res = msg.result || {};
  if (!res.ok) {
    R.appendMessage({ role: 'sys', text: res.error || 'command failed',
      level: 'warn' });
    return;
  }
  switch (res.kind) {
    case 'help':
      renderHelp(res.groups || []);
      break;
    case 'modes':
      renderModes(res);
      break;
    case 'models':
      renderModels(res);
      break;
    case 'effort':
      renderEffort(res);
      break;
    case 'themes':
      renderThemes(res);
      break;
    case 'cost':
      renderCost(res.data);
      break;
    case 'todos':
      set({ todos: res.todos || [] }, 'todos');
      R.renderTodos();
      break;
    case 'sessions':
      set({ sessions: res.sessions, active: res.active }, 'sessions');
      R.renderSessions();
      break;
    case 'scope':
      renderScope(res.data);
      break;
    case 'limits':
      renderLimits(res.data);
      break;
    case 'memory':
      R.appendMessage({
        role: 'sys',
        text: res.facts && res.facts.length
          ? 'memory:\n' + res.facts.map((f) => '  · ' + f).join('\n')
          : 'memory: (empty)',
      });
      break;
    case 'skills':
      R.appendMessage({
        role: 'sys',
        text: res.skills && res.skills.length
          ? 'skills:\n' + res.skills.map((s) =>
              `  · ${s.name}${res.enabled.includes(s.name) ? ' (pinned)' : ''} — ${s.description}`).join('\n')
          : 'skills: (none installed)',
      });
      break;
    case 'compact_pending':
      break;
    default:
      if (res.mode) {
        set({ mode: res.mode }, 'mode');
        R.renderChips();
        R.appendMessage({ role: 'sys', text: `mode → ${res.label} (${res.blurb})`,
          level: 'ok' });
      } else if (res.model) {
        set({ model: res.model, modelId: res.model_id || res.model }, 'model');
        R.renderChips();
        R.appendMessage({ role: 'sys', text: `model → ${res.model}`, level: 'ok' });
      } else if (res.effort !== undefined) {
        set({ effort: res.effort }, 'effort');
        R.renderChips();
        R.appendMessage({ role: 'sys',
          text: `effort → ${res.effort || 'off'}`, level: 'ok' });
      } else if (res.show_thinking !== undefined) {
        set({ showThinking: res.show_thinking }, 'think');
        R.appendMessage({ role: 'sys',
          text: `thinking ${res.show_thinking ? 'shown' : 'hidden'}`, level: 'ok' });
      } else if (res.palette) {
        set({ palette: res.palette, theme: res.name }, 'theme');
        R.applyPalette(res.palette);
        R.renderThemeGrid();
        themeSweep();
      } else if (res.session) {
        set({ active: res.session.uid }, 'session');
        R.renderSessions();
        // A switch carries the new session's snapshot. Without applying it the
        // tab keeps painting the *old* session's transcript under the new
        // session's name — the tab is subscribed to the new uid, so the next
        // event lands in a view that still shows the previous conversation.
        if (res.state) applyState(res.state);
      } else if (res.active !== undefined && res.state) {
        // Closing the session on screen moves the tab to another one, and the
        // reply carries that session's snapshot for the same reason a switch
        // does.
        set({ active: res.active }, 'session');
        R.renderSessions();
        applyState(res.state);
      }
  }
}

function renderHelp(groups) {
  const lines = ['COMMAND REFERENCE', ''];
  for (const g of groups) {
    lines.push(`── ${g.label} — ${g.blurb}`);
    for (const [cmd, desc] of g.rows) {
      lines.push(`  ${cmd.padEnd(34)} ${desc}`);
    }
    lines.push('');
  }
  R.appendMessage({ role: 'sys', text: lines.join('\n') });
}

function renderModes(res) {
  const lines = ['AGENT MODE', ''];
  for (const [name, spec] of Object.entries(res.modes)) {
    const mark = name === res.current ? '◉' : '○';
    lines.push(`  ${mark} ${name.padEnd(12)} ${spec.blurb}`);
  }
  lines.push('', '  /mode <name>');
  R.appendMessage({ role: 'sys', text: lines.join('\n') });
}

function renderModels(res) {
  // The panel is open: fill it with buttons. The transcript line is the
  // fallback for a `/model` typed at the prompt, where there is no panel to
  // paint into and the operator is reading the transcript.
  if (!el['model-panel'].hidden) {
    R.renderModelList(res.models || [], res.current);
    return;
  }
  const lines = ['MODELS', ''];
  for (const m of res.models) {
    lines.push(`  ${m === res.current ? '◉' : '○'} ${m}`);
  }
  lines.push('', '  /model <name>');
  R.appendMessage({ role: 'sys', text: lines.join('\n') });
}

function renderEffort(res) {
  const lines = ['REASONING EFFORT', '', `  now: ${res.current || 'off'}`, ''];
  for (const level of res.levels) {
    lines.push(`  ${level === res.current ? '◉' : '○'} ${level}`);
  }
  lines.push('', '  /effort low|medium|high|off');
  R.appendMessage({ role: 'sys', text: lines.join('\n') });
}

function renderThemes(res) {
  R.appendMessage({
    role: 'sys',
    text: `theme: ${res.current}\n  curated: ${res.themes.join(', ')}\n`
      + `  any colour: ${res.suggestions.join(', ')}`,
  });
}

function renderCost(d) {
  R.appendMessage({
    role: 'sys',
    text: [
      'SESSION ACCOUNTING', '',
      `  model          ${d.model}`,
      `  turns          ${d.turns}`,
      `  input tokens   ${d.input_tokens}`,
      `  output tokens  ${d.output_tokens}`,
      `  last turn      $${Number(d.last_turn || 0).toFixed(4)}`,
      `  session total  $${Number(d.cost || 0).toFixed(4)}`,
    ].join('\n'),
  });
}

function renderScope(d) {
  R.appendMessage({
    role: 'sys',
    text: [
      'SCOPE', '',
      `  guard   ${d.armed ? 'ARMED' : 'unarmed'}`,
      `  allow   ${d.allow || '(none)'}`,
      `  deny    ${d.deny || '(none)'}`,
    ].join('\n'),
  });
}

function renderLimits(d) {
  R.appendMessage({
    role: 'sys',
    text: [
      'LIMITS', '',
      `  context window     ${d.context_window}`,
      `  compact threshold  ${d.compact_threshold}`,
      `  output ceiling     ${d.output_ceiling}`,
      `  protocol           ${d.protocol}`,
      `  endpoint           ${d.endpoint}`,
    ].join('\n'),
  });
}

/* ── tool summaries ─────────────────────────────────────────────────────── */

function summariseCall(name, args) {
  if (name === 'bash') return '$ ' + (args.command || '');
  if (['read_file', 'write_file', 'edit_file', 'list_dir'].includes(name)) {
    return args.path || '';
  }
  if (name === 'glob') return `${args.pattern || ''} in ${args.path || '.'}`;
  if (name === 'grep') return `/${args.pattern || ''}/ in ${args.path || '.'}`;
  if (name === 'search_web') return args.query || '';
  if (name === 'web_fetch') return args.url || '';
  if (name === 'browse') return args.url || '';
  if (name === 'pb_open') return args.url || '';
  if (name === 'pb_act') return `${args.action || '?'}${args.mark != null ? ' #' + args.mark : ''}`;
  if (name === 'todo_set') return `${(args.items || []).length} items`;
  if (name === 'report_finding') return args.title || '';
  return Object.keys(args).slice(0, 3).join(', ');
}

/* ── the operator's input ───────────────────────────────────────────────── */

function sendPrompt() {
  const text = el.input.value.trim();
  if (!text) return;
  el.input.value = '';
  R.autoGrow();

  if (text.startsWith('/')) {
    conn.send({ op: 'command', text, session: state.active });
    return;
  }
  conn.send({ op: 'prompt', text, session: state.active });
}

function runCommand(cmd) {
  conn.send({ op: 'command', text: cmd, session: state.active });
}

/* ── the theme panel ────────────────────────────────────────────────────── */

function toggleThemePanel(force) {
  const panel = el['theme-panel'];
  const show = force !== undefined ? force : panel.hidden;
  panel.hidden = !show;
  if (show) R.renderThemeGrid();
}

function setTheme(name) {
  conn.send({ op: 'theme', name });
}

/* ── the model picker ───────────────────────────────────────────────────── */

/* The chip opens a panel of buttons rather than printing a list into the
 * transcript. The list is the engine's answer to `/model` with no argument —
 * whatever the active upstream actually serves — and each row is a click that
 * sends the same `/model <id>` the operator would have typed. */
function toggleModelPanel(force) {
  const panel = el['model-panel'];
  const show = force !== undefined ? force : panel.hidden;
  panel.hidden = !show;
  if (show) {
    // Paint what we already know, then ask for the live list. The cached
    // `state.modelId` is one row and the fetch is a round trip; showing the
    // current model immediately means the panel is never empty while it waits.
    // `modelId` is the wire id the list is keyed by — `model` is the display
    // name, which an aliased source may spell differently.
    R.renderModelList(state.modelId ? [state.modelId] : [], state.modelId);
    conn.send({ op: 'command', text: '/model', session: state.active });
  }
}

function setModel(name) {
  conn.send({ op: 'model', model: name });
  toggleModelPanel(false);
}

/* ── the palette ────────────────────────────────────────────────────────── */

const PALETTE_ITEMS = [
  { cmd: '/help', desc: 'command reference' },
  { cmd: '/mode', desc: 'show or switch the agent mode' },
  { cmd: '/mode danger', desc: 'full auto, no questions' },
  { cmd: '/mode blackhat', desc: 'offensive doctrine' },
  { cmd: '/mode plan', desc: 'read-only' },
  { cmd: '/model', desc: 'show or switch the model' },
  { cmd: '/effort', desc: 'how hard the model thinks' },
  { cmd: '/effort high', desc: 'think harder' },
  { cmd: '/effort off', desc: 'no reasoning' },
  { cmd: '/think', desc: 'toggle showing reasoning' },
  { cmd: '/theme', desc: 'show or switch the theme' },
  { cmd: '/theme amber', desc: 'amber palette' },
  { cmd: '/theme cyan', desc: 'cyan palette' },
  { cmd: '/theme green', desc: 'green palette' },
  { cmd: '/clear', desc: 'wipe the transcript' },
  { cmd: '/compact', desc: 'summarise history' },
  { cmd: '/cost', desc: 'session accounting' },
  { cmd: '/todos', desc: 'the model\'s todo list' },
  { cmd: '/limits', desc: 'context window and caps' },
  { cmd: '/scope', desc: 'scope guard status' },
  { cmd: '/memory', desc: 'what ZimZilla remembers' },
  { cmd: '/skills', desc: 'installed skills' },
  { cmd: '/sessions', desc: 'list the open sessions' },
  { cmd: '/new-session', desc: 'open another conversation' },
];

function openPalette() {
  R.openPalette(PALETTE_ITEMS);
}

/* ── the rain ───────────────────────────────────────────────────────────── */

let rain = null;

function toggleRain() {
  if (!rain) return;
  if (rain.running) {
    rain.stop();
    set({ rain: false }, 'rain');
  } else {
    rain.start();
    set({ rain: true }, 'rain');
  }
  el.rain.classList.toggle('off', !rain.running);
}

/* ── the public API the renderer calls back into ────────────────────────── */

window.__zim = {
  switchSession(uid) {
    conn.send({ op: 'switch_session', uid });
  },
  closeSession(uid) {
    conn.send({ op: 'close_session', uid });
  },
  setTheme,
  setModel,
  runCommand,
};

/* ── boot ───────────────────────────────────────────────────────────────── */

function wire() {
  el['btn-send'].onclick = sendPrompt;
  el.input.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' && !ev.shiftKey) {
      ev.preventDefault();
      sendPrompt();
    }
  });
  el.input.addEventListener('input', R.autoGrow);

  el['btn-cancel'].onclick = () => conn.send({ op: 'cancel', session: state.active });
  el['btn-clear'].onclick = () => conn.send({ op: 'command', text: '/clear', session: state.active });
  el['btn-compact'].onclick = () => conn.send({ op: 'compact', session: state.active });
  el['btn-new-session'].onclick = () => conn.send({ op: 'new_session' });

  el['btn-theme'].onclick = () => toggleThemePanel();
  el['theme-close'].onclick = () => toggleThemePanel(false);
  el['theme-custom-apply'].onclick = () => {
    const value = el['theme-custom-input'].value.trim();
    if (value) setTheme(value);
  };
  el['theme-custom-input'].addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') el['theme-custom-apply'].click();
  });

  el['btn-rain'].onclick = toggleRain;

  el['chip-mode'].onclick = () => runCommand('/mode');
  el['chip-model'].onclick = () => toggleModelPanel();
  el['chip-effort'].onclick = () => runCommand('/effort');

  el['model-close'].onclick = () => toggleModelPanel(false);
  el['model-custom-apply'].onclick = () => {
    const value = el['model-custom-input'].value.trim();
    if (value) setModel(value);
  };
  el['model-custom-input'].addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') el['model-custom-apply'].click();
  });

  el['perm-yes'].onclick = () => R.answerPermission('yes');
  el['perm-no'].onclick = () => R.answerPermission('no');
  el['perm-always'].onclick = () => R.answerPermission('always');

  el['palette-input'].addEventListener('input', (ev) => R.renderPalette(ev.target.value));
  el['palette-input'].addEventListener('keydown', (ev) => {
    if (ev.key === 'ArrowDown') { ev.preventDefault(); R.paletteMove(1); }
    else if (ev.key === 'ArrowUp') { ev.preventDefault(); R.paletteMove(-1); }
    else if (ev.key === 'Enter') { ev.preventDefault(); R.palettePick(); }
    else if (ev.key === 'Escape') { R.closePalette(); }
  });
  el['palette'].addEventListener('click', (ev) => {
    if (ev.target === el['palette']) R.closePalette();
  });

  document.addEventListener('keydown', (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'k') {
      ev.preventDefault();
      openPalette();
    } else if (ev.key === 'Escape') {
      if (!el['theme-panel'].hidden) toggleThemePanel(false);
      if (!el['model-panel'].hidden) toggleModelPanel(false);
      if (!el['palette'].hidden) R.closePalette();
    }
  });

  // Click outside a panel closes it. Each panel has its own opener, so the
  // click that opened it is not also the click that closes it.
  document.addEventListener('click', (ev) => {
    const theme = el['theme-panel'];
    if (!theme.hidden && !theme.contains(ev.target)
        && !el['btn-theme'].contains(ev.target)) {
      toggleThemePanel(false);
    }
    const model = el['model-panel'];
    if (!model.hidden && !model.contains(ev.target)
        && !el['chip-model'].contains(ev.target)) {
      toggleModelPanel(false);
    }
  });
}

function boot() {
  wire();
  bindVisibility();

  // The activity feed is the one panel that is not driven by an event arm —
  // `noteActivity` is called from a dozen places, so it emits and this
  // subscription repaints. Everything else repaints from its own handler.
  subscribe((_state, reason) => {
    if (reason === 'activity') R.renderActivity();
  });

  rain = startRain(el.rain);
  rain.start();

  playBoot(() => {
    R.focusInput();
    conn.connect();
  });
}

boot();

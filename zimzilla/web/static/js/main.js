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
import * as P from './panes.js';
import * as T from './term.js';
import * as H from './hunt.js';
import {
  playBoot, startRain, bindVisibility, themeSweep, flash,
} from './anim.js';

const el = R.cacheElements();
P.cachePaneElements();
T.cacheTermElements();
H.cacheHuntElements();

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
      set({
        palette: msg.palette,
        theme: msg.name,
        systemSwatch: msg.system_swatch || state.systemSwatch,
      }, 'theme');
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
      // A `pb_*` or `rce_*` call is the model driving the shared browser or
      // the shared shell. The drawer opens on it: the operator asked to see
      // what it does, and a tool card that says "pb_open" is not seeing it.
      openPaneForTool(msg.name);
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
      // The tool's own meta says what the pane should do with it: a `pb_open`
      // carries the screenshot path, a `pb_close` says hide, a `pb_net` says
      // refresh. The engine already decided; the client only has to obey.
      applyPaneMeta(msg.name, msg.meta);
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
      // A cancelled turn never delivers the result of the tool it was in the
      // middle of, so the card would say RUNNING for ever.
      R.abandonRunningTools();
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

    // The pentest browser and the RCE shell record their journals on worker
    // threads, and the harness routes them onto the bus. These two arms are
    // what make a `pb_act` or an `rce_exec` visible while it is happening
    // rather than after the turn ends — the whole reason the workbench exists.
    case 'pentest_event':
      P.pentestEvent(msg.event);
      P.markUnseen('pentest');
      break;

    case 'rce_event':
      P.rceEvent(msg.event);
      P.markUnseen('rce');
      break;

    // The live terminal. A `bash` call is a command the model is running on
    // this machine, and the operator asked to watch it: the pane opens on the
    // command, paints its output as it arrives, and says how it exited. The
    // three events are the whole lifecycle — start, chunk, done — and the
    // chunks are coalesced by the bus, so a scan printing a line every
    // millisecond arrives at 30 frames a second rather than a thousand.
    case 'shell_start':
      T.shellStart(msg);
      break;

    case 'shell_output':
      T.shellOutput(msg);
      break;

    case 'shell_done':
      T.shellDone(msg);
      break;

    // The bug-hunt console. `/bug-hunt` is not a turn: it runs its own recon
    // agent, its own planner and ten concurrent workers, and streams a whole
    // vocabulary of `hunt_*` events. Every one of them is the console's, so
    // they are matched by prefix rather than listed — a new hunt event the
    // engine grows reaches the console without a second edit here.
    case 'hunt_begin':
    case 'hunt_recon_start':
    case 'hunt_recon_text':
    case 'hunt_recon_tool':
    case 'hunt_recon_done':
    case 'hunt_recon_skipped':
    case 'hunt_refused':
    case 'hunt_wave_start':
    case 'hunt_plan_text':
    case 'hunt_plan_tool':
    case 'hunt_plan':
    case 'hunt_agent_start':
    case 'hunt_agent_tool':
    case 'hunt_agent_result':
    case 'hunt_agent_text':
    case 'hunt_agent_done':
    case 'hunt_finding':
    case 'hunt_wave_end':
    case 'hunt_summary_done':
    case 'hunt_end':
    case 'hunt_stopping':
    case 'hunt_closed':
      H.huntEvent(msg);
      H.markUnseen();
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
    systemSwatch: s.system_swatch || '',
    modes: s.modes || {},
    mode: s.mode,
    model: s.model,
    modelId: s.model_id,
    effort: s.effort,
    effortLevels: s.effort_levels || [],
    workdir: s.workdir,
    endpoint: s.endpoint,
    source: s.source,
    sourceLabel: s.source_label || s.source,
    sources: s.sources || [],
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
    // The viewport the pentest browser was launched at, so a click on the
    // picture maps back to a page pixel. It is a fact about the browser, not
    // about this tab.
    pentestViewport: (s.pentest && s.pentest.viewport) || state.pentestViewport,
  }, 'state');

  R.applyPalette(s.palette);
  R.renderSessions();
  R.renderTodos();
  R.renderChips();
  R.renderGauge();
  R.renderStats();
  R.renderThemeGrid();
  R.renderStageState();
  // The panes, so a tab that opens mid-engagement paints the browser and the
  // shell that are already running rather than an empty drawer. The journals
  // are per-session, so the pane's copy is cleared first: appending the new
  // session's snapshot to the old session's log would show one engagement's
  // requests under another's name.
  P.resetPanes();
  if (s.pentest) P.renderPentest(s.pentest);
  if (s.rce) P.renderRce(s.rce);
  // The live terminal, on the same terms: a tab that opens mid-scan paints
  // the scan rather than an empty box. The shells are per-session, so the
  // pane's copy is cleared first — appending the new session's output to the
  // old session's box would show one engagement's scan under another's name.
  T.resetTerm();
  if (s.shells) T.renderShells(s.shells);
  // The bug-hunt console, on the same terms: a tab that opens mid-wave paints
  // the web, the tracker and the campaign store rather than an empty panel.
  // The live view is per-session, so it is cleared first — leaving one
  // session's wave on screen under another session's name is the same bug the
  // pane journals had.
  H.resetHunt();
  if (s.hunt) H.renderHunt(s.hunt);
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

/* ── the workbench, driven by the model's own tool calls ───────────────── */

/* Which tools belong to which pane. A `pb_*` call is the shared browser, an
 * `rce_*` call is the shared shell; anything else is not the workbench's
 * business and must not yank the drawer open. */
function paneForTool(name) {
  if (!name) return '';
  if (name.startsWith('pb_')) return 'pentest';
  if (name.startsWith('rce_')) return 'rce';
  return '';
}

/* The drawer opens when the model reaches for a pane tool. This is the fix
 * for "I told it to do something with pb but the pentest browser is nowhere
 * to be seen": the pane was running in the background and the operator had
 * no way to know. */
function openPaneForTool(name) {
  const pane = paneForTool(name);
  if (!pane) return;
  P.openWorkbench(pane);
  P.markSeen(pane);
  // The snapshot is what paints a pane that has never been opened: the
  // journal, the URL, the picture. It is cheap — neither snapshot touches
  // Playwright or a socket.
  conn.send({ op: pane, session: state.active });
}

/* The tool's meta is the engine telling the pane what to do with the result.
 * `pentest_pane.action` is `show` (a page was opened or acted on), `refresh`
 * (a read call) or `hide` (`pb_close`); `rce_pane` is the same shape. */
function applyPaneMeta(name, meta) {
  if (!meta) return;
  const pb = meta.pentest_pane;
  if (pb) {
    const action = pb.action || 'show';
    if (action === 'hide') {
      P.closeWorkbench();
    } else if (action === 'show') {
      P.openWorkbench('pentest');
      P.markSeen('pentest');
      if (pb.url) P.getPaneEl('pb-url').value = pb.url;
      if (pb.shot) P.setShot(pb.shot);
    }
    return;
  }
  const rce = meta.rce_pane;
  if (rce) {
    const action = rce.action || 'show';
    if (action === 'show') {
      P.openWorkbench('rce');
      P.markSeen('rce');
    }
  }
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
    // A source with no credential is not a dead end: the engine says which
    // command sets one, and the picker turns that into the key box rather
    // than a line of text the operator has to act on in a terminal.
    if (res.needs_key && res.key) {
      const row = (state.sources || []).find((s) => s.key === res.key)
        || { key: res.key, label: res.label || res.key, setup: res.setup };
      pendingSourceKey = res.key;
      if (el['source-panel'].hidden) toggleSourcePanel(true);
      R.showSourceKey(row);
      return;
    }
    // A live catalog that could not be fetched is the panel's news, not the
    // transcript's: the operator is looking at the panel, and an empty list
    // with no reason reads as "this upstream serves nothing". Only when the
    // panel is actually empty, though — a failed refresh must not wipe a list
    // that is already on screen.
    if (res.kind === 'source_models_live' && !el['model-panel'].hidden
        && res.key === state.source && !R.modelListHasRows()) {
      R.renderModelNote(res.error || 'could not list this upstream\'s models');
      return;
    }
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
    case 'sources':
      renderSources(res);
      break;
    case 'source_models':
      renderSourceModels(res);
      break;
    case 'source_models_live':
      renderSourceModelsLive(res);
      break;
    case 'source_switched':
      applySourceSwitch(res);
      break;
    case 'source_key_saved':
      applySourceKeySaved(res);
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
    case 'pentest':
      // The snapshot for a pane that is opening, or the answer to
      // `/pentest-browser`. It paints the pane; the drawer opens only if it
      // is closed — a snapshot arriving while the operator is on the RCE tab
      // must not yank them back to the browser.
      if (!P.isOpen()) P.openWorkbench('pentest');
      P.markSeen('pentest');
      P.renderPentest(res);
      break;
    case 'pentest_acted':
      // An operator click landed. The picture is the input device, so the
      // answer carries the fresh shot; the journal event arrives on its own
      // through `pentest_event`.
      if (res.shot) P.setShot(res.shot);
      break;
    case 'pentest_closed':
      P.closeWorkbench();
      break;
    case 'rce':
      if (!P.isOpen()) P.openWorkbench('rce');
      P.markSeen('rce');
      P.renderRce(res);
      break;
    case 'rce_ran':
      // The output is already in the journal through `rce_event`; the answer
      // is only here so a failure the journal did not record is not silent.
      if (!res.ok) {
        R.appendMessage({ role: 'sys', text: res.error || 'rce failed',
          level: 'warn' });
      }
      break;
    case 'rce_selected':
      conn.send({ op: 'rce', session: state.active });
      break;
    case 'rce_closed':
      conn.send({ op: 'rce', session: state.active });
      break;
    // The bug-hunt console's own answers. `hunt` is the snapshot (the campaign
    // in flight and the store on disk), `hunt_campaign` is one campaign read
    // back in full, and the two summary kinds are the closing report.
    case 'hunt':
      H.renderHunt(res);
      break;
    case 'hunt_campaign':
      H.renderCampaign(res);
      break;
    case 'hunt_started':
      // The engine accepted the campaign. The events that follow paint it; the
      // answer is only here so the console can say which wave it is on.
      H.huntStarted(res);
      break;
    case 'hunt_stopping':
      H.huntStopping(res);
      break;
    case 'hunt_summary_queued':
      H.huntSummaryQueued(res);
      break;
    case 'hunt_summary_ready':
      H.huntSummaryReady(res);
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
        set({
          palette: res.palette,
          theme: res.name,
          systemSwatch: res.system_swatch || state.systemSwatch,
        }, 'theme');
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
  // The panel is open: fill it with buttons. The transcript line is the
  // fallback for a `/mode` typed at the prompt, where there is no panel to
  // paint into and the operator is reading the transcript.
  if (!el['mode-panel'].hidden) {
    R.renderModeList(res.modes, res.current);
    return;
  }
  const lines = ['AGENT MODE', ''];
  for (const [name, spec] of Object.entries(res.modes)) {
    const mark = name === res.current ? '◉' : '○';
    lines.push(`  ${mark} ${name.padEnd(12)} ${spec.blurb}`);
  }
  lines.push('', '  /mode <name>');
  R.appendMessage({ role: 'sys', text: lines.join('\n') });
}

function renderModels(res) {
  // `/models <source>` answers the same `kind` as `/model`, and is told apart
  // by the `key` it carries. It is a *free* list for a named upstream, so it
  // goes to the transcript with a heading that says so — painting it into the
  // model panel would replace the picker's list with a filtered one and leave
  // the operator unable to pick a paid model at all.
  if (res.key) {
    const label = (res.label || res.key).toUpperCase();
    const lines = [`${label} — FREE MODELS`, ''];
    for (const m of res.models || []) lines.push(`  ○ ${m}`);
    if (!(res.models || []).length) lines.push('  (nothing free on this upstream)');
    lines.push('', '  /model <name>');
    R.appendMessage({ role: 'sys', text: lines.join('\n') });
    return;
  }
  // The panel is open: fill it with buttons. The transcript line is the
  // fallback for a `/model` typed at the prompt, where there is no panel to
  // paint into and the operator is reading the transcript.
  if (!el['model-panel'].hidden) {
    // An empty cached list is not painted: for the upstreams whose catalog is
    // fetched rather than declared, the live fetch is already in flight and
    // "no models reported" would be a lie that lasts one round trip.
    if ((res.models || []).length) R.renderModelList(res.models, res.current);
    return;
  }
  const lines = ['MODELS', ''];
  for (const m of res.models) {
    lines.push(`  ${m === res.current ? '◉' : '○'} ${m}`);
  }
  lines.push('', '  /model <name>');
  R.appendMessage({ role: 'sys', text: lines.join('\n') });
}

function renderSources(res) {
  // The panel is open: fill it with buttons. The transcript line is the
  // fallback for a `/source` typed at the prompt, where there is no panel to
  // paint into and the operator is reading the transcript.
  if (!el['source-panel'].hidden) {
    set({ sources: res.sources || [], source: res.current || state.source },
      'sources');
    R.renderSourceList(res.sources || [], res.current);
    R.renderSourceChip();
    return;
  }
  const lines = ['UPSTREAM', ''];
  for (const s of res.sources || []) {
    const mark = s.key === res.current ? '◉' : '○';
    const key = s.has_key ? '' : '  (no key)';
    lines.push(`  ${mark} ${s.key.padEnd(14)} ${s.label}${key}`);
  }
  lines.push('', '  /source <name>');
  R.appendMessage({ role: 'sys', text: lines.join('\n') });
}

/* The model list for the upstream the operator just picked. The panel is
 * already open on the upstream list, so the models replace it — the two are
 * one gesture: pick the route, then pick the model on it. */
function renderSourceModels(res) {
  const panelOpen = !el['model-panel'].hidden;
  if (panelOpen && res.key === state.source) {
    // A cold cache answers an empty list for the sources whose catalog is
    // fetched rather than declared. The live fetch is already in flight and
    // will paint the real one, so an empty cached answer is not painted at
    // all — "no models reported" would be a lie that lasts one round trip.
    if ((res.models || []).length) {
      R.renderModelList(res.models, res.current);
    }
    return;
  }
  // A list for a source that is not the live one, or a list nobody asked to
  // see in a panel: show it in the transcript rather than repainting the model
  // panel with a list that would switch the session to a model on a route it
  // is not on.
  const lines = [`${res.label || res.key} — MODELS`, ''];
  for (const m of res.models || []) lines.push(`  ○ ${m}`);
  if (!(res.models || []).length) lines.push('  (no models reported)');
  R.appendMessage({ role: 'sys', text: lines.join('\n') });
}

/* The live catalog for the upstream the panel is showing. This is the answer
 * that matters for the sources whose list is fetched rather than declared —
 * Gemini, UnoRouter, OpenRouter, AIHubMix, TokenHarbour, BeatAPI, InfronAI —
 * where the cached read is empty until something warms it.
 *
 * It is painted only if the panel is still open on that upstream: a slow
 * gateway must not repaint the panel with a list belonging to a route the
 * operator has since left. A failure is shown in the panel rather than the
 * transcript, because the panel is where the operator is looking and an empty
 * list with no reason reads as "this upstream serves nothing". */
function renderSourceModelsLive(res) {
  if (el['model-panel'].hidden || res.key !== state.source) return;
  // An empty live answer is not painted: a gateway that lists nothing is
  // either a source with a declared fallback already on screen or one whose
  // catalog is genuinely empty, and in both cases replacing the list with
  // "no models" loses more than it tells.
  if (!(res.models || []).length) return;
  R.renderModelList(res.models, state.modelId);
}

/* The switch landed. The engine's answer is the truth: the new source, its
 * label, the model it landed on and the refreshed catalog.
 *
 * The upstream panel closes and the model panel opens on the new route's
 * list, because that is the second half of the same gesture: the operator
 * picked which mind, and the next question is which model on it. A model the
 * previous route served is a 404 on this one, so the list has to be the new
 * upstream's — which is what `source_models` answers. */
function applySourceSwitch(res) {
  set({
    source: res.source,
    sourceLabel: res.source_label || res.label || res.source,
    sources: res.sources || state.sources,
    model: res.model || state.model,
    modelId: res.model_id || state.modelId,
    endpoint: res.endpoint || state.endpoint,
  }, 'source');
  R.renderChips();
  R.renderSourceList(state.sources, state.source);
  R.showSourceKey(null);
  pendingSourceKey = '';
  R.appendMessage({
    role: 'sys',
    text: `upstream → ${res.source_label || res.label} · model ${res.model}`,
    level: 'ok',
  });
  noteActivity(`upstream ${res.source_label || res.label}`, 'ok');
  toggleSourcePanel(false);
  // The model panel opens on the new route's list. `source_models` names the
  // source explicitly rather than asking `/model` for "whatever is active" —
  // the two agree here, and naming it is what makes the panel's list provably
  // the one belonging to the upstream the operator just picked.
  el['model-panel'].hidden = false;
  R.renderModelList(state.modelId ? [state.modelId] : [], state.modelId);
  conn.send({ op: 'source_models', source: res.source, session: state.active });
  // And the live catalog, which is the only answer for the upstreams whose
  // list is fetched rather than declared. It is a separate op because it is a
  // network round-trip: the cached list paints the panel now, this replaces it
  // when the gateway answers.
  conn.send({ op: 'source_models_live', source: res.source });
}

/* A key was stored. The catalog came back with it, so the row that said
 * "no key" now has one — and the switch follows, because saving a key for a
 * source you just clicked is a request to use it. */
function applySourceKeySaved(res) {
  set({ sources: res.sources || state.sources }, 'sources');
  R.renderSourceList(state.sources, state.source);
  R.renderSourceChip();
  R.appendMessage({
    role: 'sys',
    text: `${res.label} key saved (…${res.tail || '????'}) to ${res.path || 'profile'}`,
    level: 'ok',
  });
  noteActivity(`${res.label} key saved`, 'ok');
  const key = res.key || pendingSourceKey;
  pendingSourceKey = '';
  R.showSourceKey(null);
  if (key) switchSource(key);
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

/* ── the stop button ────────────────────────────────────────────────────── */

/* Stop is Ctrl+C. The engine's `cancel` op is the same one the TUI's Ctrl+C
 * sends: it sets the session's cancelled flag, cancels the turn task and
 * stops a running hunt. The button and the key are one function so they can
 * never drift apart. */
function stopTurn() {
  if (!state.busy) return;
  conn.send({ op: 'cancel', session: state.active });
  noteActivity('stopping…', 'err');
}

/* ── the mode picker ────────────────────────────────────────────────────── */

/* The chip opens a panel of modes rather than printing a list into the
 * transcript. The list is the engine's answer to `/mode` with no argument —
 * which modes exist and what each one does is a fact only the engine has —
 * and each row is a click that sends the same `/mode <name>` the operator
 * would have typed. */
function toggleModePanel(force) {
  const panel = el['mode-panel'];
  const show = force !== undefined ? force : panel.hidden;
  panel.hidden = !show;
  if (show) {
    // Paint what the snapshot already knows, then ask for the live list. The
    // panel is never empty while it waits.
    R.renderModeList(state.modes || {}, state.mode);
    conn.send({ op: 'command', text: '/mode', session: state.active });
  }
}

function setMode(name) {
  conn.send({ op: 'mode', mode: name, session: state.active });
  toggleModePanel(false);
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
    // `/model` answers the cache, which is empty for the upstreams whose list
    // is fetched rather than declared. The live fetch is what fills the panel
    // for those, and it is a separate op because it is a network round-trip.
    if (state.source) conn.send({ op: 'source_models_live', source: state.source });
  }
}

function setModel(name) {
  conn.send({ op: 'model', model: name });
  toggleModelPanel(false);
}

/* ── the upstream picker ────────────────────────────────────────────────── */

/* The chip between the mode and the model opens a panel of upstreams. The
 * list is the engine's (`/source` with no argument) — which sources exist,
 * which have a key and which is live are facts only the engine has.
 *
 * A row with no key is not a dead end: the click opens the key box under the
 * list, and saving a key there switches to it. That is the whole point of
 * putting the upstream next to the model — the operator picks the mind they
 * want and supplies the credential in the same gesture, instead of being sent
 * to a terminal to type a command. */
function toggleSourcePanel(force) {
  const panel = el['source-panel'];
  const show = force !== undefined ? force : panel.hidden;
  panel.hidden = !show;
  if (show) {
    // Paint what we already know, then ask for the live list. The cached
    // catalog is in the snapshot, so the panel is never empty while it waits.
    R.renderSourceList(state.sources || [], state.source);
    R.showSourceKey(null);
    conn.send({ op: 'command', text: '/source', session: state.active });
  } else {
    R.showSourceKey(null);
  }
}

/* A row was clicked. With a key: switch. Without one: ask for it. */
function pickSource(key) {
  const row = (state.sources || []).find((s) => s.key === key);
  if (row && !row.has_key) {
    pendingSourceKey = key;
    R.showSourceKey(row);
    return;
  }
  pendingSourceKey = '';
  R.showSourceKey(null);
  switchSource(key);
}

function switchSource(key) {
  conn.send({ op: 'source', source: key, session: state.active });
}

/* The key box's save button. The key goes to the engine, which writes the
 * mode-600 profile and answers with the new catalog; the switch follows in
 * the same round-trip so the operator does not have to click the row twice. */
function saveSourceKey() {
  const key = el['source-key-input'].value.trim();
  if (!key || !pendingSourceKey) return;
  el['source-key-input'].value = '';
  conn.send({ op: 'source_key', source: pendingSourceKey, key });
}

let pendingSourceKey = '';

/* ── the palette ────────────────────────────────────────────────────────── */

const PALETTE_ITEMS = [
  { cmd: '/help', desc: 'command reference' },
  { cmd: '/mode', desc: 'show or switch the agent mode' },
  { cmd: '/mode danger', desc: 'full auto, no questions' },
  { cmd: '/mode blackhat', desc: 'offensive doctrine' },
  { cmd: '/mode plan', desc: 'read-only' },
  { cmd: '/model', desc: 'show or switch the model' },
  { cmd: '/models', desc: 'the free models of this upstream' },
  { cmd: '/source', desc: 'show or switch the upstream' },
  { cmd: '/effort', desc: 'how hard the model thinks' },
  { cmd: '/effort high', desc: 'think harder' },
  { cmd: '/effort off', desc: 'no reasoning' },
  { cmd: '/think', desc: 'toggle showing reasoning' },
  { cmd: '/theme', desc: 'show or switch the theme' },
  { cmd: '/theme amber', desc: 'amber palette' },
  { cmd: '/theme cyan', desc: 'cyan palette' },
  { cmd: '/theme green', desc: 'green palette' },
  { cmd: '/theme system', desc: 'the desktop theme' },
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
  setMode,
  pickSource,
  switchSource,
  runCommand,
  // The workbench. The pane's own buttons and the picture's click handler
  // call back through here, so the socket stays in one place.
  pentestAct(payload) {
    conn.send({ op: 'pentest_act', session: state.active, ...payload });
  },
  pentestGoto(url) {
    conn.send({ op: 'pentest_act', action: 'goto', url, session: state.active });
  },
  pentestClose() {
    conn.send({ op: 'pentest_close', session: state.active });
  },
  rceExec(command) {
    conn.send({ op: 'rce_exec', command, session: state.active });
  },
  rceSelect(sessionId) {
    conn.send({ op: 'rce_select', session_id: sessionId, session: state.active });
  },
  rceClose(sessionId) {
    conn.send({ op: 'rce_close', session_id: sessionId, session: state.active });
  },
  // The live terminal. The pane's own buttons call back through here so the
  // socket stays in one place.
  termToggle() { T.toggleTerm(); },
  termClose() { T.closeTerm(); },
  // The bug-hunt console. The HACK button, the stop button, a campaign row and
  // a severity lane all call back through here, so the socket stays in one
  // place and the console never touches `conn` itself.
  huntStart(payload) {
    conn.send({ op: 'hunt_start', session: state.active, ...payload });
  },
  huntStop() {
    conn.send({ op: 'hunt_stop', session: state.active });
  },
  huntRefresh() {
    conn.send({ op: 'hunt', session: state.active });
  },
  huntCampaign(scope) {
    conn.send({ op: 'hunt_campaign', scope, session: state.active });
  },
  huntSummary() {
    conn.send({ op: 'hunt_summary', session: state.active });
  },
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

  el['btn-cancel'].onclick = stopTurn;
  el['btn-stop'].onclick = stopTurn;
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

  el['chip-mode'].onclick = () => toggleModePanel();
  el['chip-source'].onclick = () => toggleSourcePanel();
  el['chip-model'].onclick = () => toggleModelPanel();
  el['chip-effort'].onclick = () => runCommand('/effort');

  el['mode-close'].onclick = () => toggleModePanel(false);

  // The workbench: the drawer, its two tabs, and the controls inside each.
  // Opening it asks for a fresh snapshot: the one in `state` was taken when
  // the tab connected, and a browser the model has driven since then is not
  // the browser that snapshot describes.
  P.getPaneEl('btn-workbench').onclick = () => {
    P.toggleWorkbench();
    if (P.isOpen()) {
      conn.send({ op: 'pentest', session: state.active });
      conn.send({ op: 'rce', session: state.active });
    }
  };
  P.getPaneEl('wb-close').onclick = () => P.closeWorkbench();
  P.getPaneEl('wb-tab-pentest').onclick = () => {
    P.showPane('pentest');
    P.markSeen('pentest');
    conn.send({ op: 'pentest', session: state.active });
  };
  P.getPaneEl('wb-tab-rce').onclick = () => {
    P.showPane('rce');
    P.markSeen('rce');
    conn.send({ op: 'rce', session: state.active });
  };

  P.getPaneEl('pb-go').onclick = () => {
    const url = P.getPaneEl('pb-url').value.trim();
    if (url) window.__zim.pentestGoto(url);
  };
  P.getPaneEl('pb-url').addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') P.getPaneEl('pb-go').click();
  });
  P.getPaneEl('pb-reload').onclick = () => window.__zim.pentestAct({ action: 'reload' });
  P.getPaneEl('pb-close').onclick = () => window.__zim.pentestClose();
  // The picture is the input device: a click on it is a click on the page.
  P.getPaneEl('pb-img').addEventListener('click', (ev) => P.shotClick(ev));

  P.getPaneEl('rce-run').onclick = () => {
    const command = P.getPaneEl('rce-cmd').value.trim();
    if (!command) return;
    P.getPaneEl('rce-cmd').value = '';
    window.__zim.rceExec(command);
  };
  P.getPaneEl('rce-cmd').addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') P.getPaneEl('rce-run').click();
  });

  // The live terminal: minimise keeps the command running and the title bar
  // saying so; close hides the pop-up and the next bash call opens it again.
  T.getTermEl('term-min').onclick = () => T.minimiseTerm();
  T.getTermEl('term-close').onclick = () => T.closeTerm();
  // Drag the title bar to move it, drag the corner grip to resize it. The
  // placement is remembered, so a terminal the operator moved stays moved.
  T.initTermDrag();
  el['btn-term'].onclick = () => {
    T.toggleTerm();
    if (T.isOpen()) T.markSeen();
  };

  // The bug-hunt console: the drawer, the target form, the stop button, the
  // three tabs and the detail drawer. Opening it asks for a fresh snapshot —
  // the one in `state` was taken when the tab connected, and a campaign that
  // has run a wave since then is not the campaign that snapshot describes.
  H.getHuntEl('btn-hunt').onclick = () => {
    H.toggleHunt();
    if (H.isOpen()) {
      H.markSeen();
      conn.send({ op: 'hunt', session: state.active });
    }
  };
  H.getHuntEl('hunt-close').onclick = () => H.closeHunt();
  H.getHuntEl('hunt-min').onclick = () => H.toggleMinimised();
  H.getHuntEl('hunt-go').onclick = () => H.startHunt();
  H.getHuntEl('hunt-stop').onclick = () => H.stopHunt();
  H.getHuntEl('hunt-target').addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') H.startHunt();
  });
  for (const tab of ['recon', 'report', 'findings']) {
    H.getHuntEl(`hunt-tab-${tab}`).onclick = () => H.showTab(tab);
  }
  H.getHuntEl('hunt-detail-close').onclick = () => H.closeDetail();
  H.getHuntEl('hunt-web-toggle').onclick = () => H.toggleWeb();
  H.bindHuntResize();

  el['source-close'].onclick = () => toggleSourcePanel(false);
  el['source-key-save'].onclick = () => saveSourceKey();
  el['source-key-input'].addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') el['source-key-save'].click();
  });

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
    } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'c') {
      // Ctrl+C is stop, the same as the TUI. It only fires when there is a
      // turn to stop and the operator is not selecting text — a copy that
      // silently killed a turn would be the worst kind of surprise.
      const selecting = String(window.getSelection() || '').length > 0;
      if (state.busy && !selecting) {
        ev.preventDefault();
        stopTurn();
      }
    } else if (ev.key === 'Escape') {
      if (!el['theme-panel'].hidden) toggleThemePanel(false);
      if (!el['model-panel'].hidden) toggleModelPanel(false);
      if (!el['source-panel'].hidden) toggleSourcePanel(false);
      if (!el['mode-panel'].hidden) toggleModePanel(false);
      if (!el['palette'].hidden) R.closePalette();
      // The console's detail drawer closes first, then the console itself —
      // Escape backs out one layer at a time, the way a drawer should.
      if (H.isDetailOpen()) H.closeDetail();
      else if (H.isOpen()) H.closeHunt();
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
    const source = el['source-panel'];
    if (!source.hidden && !source.contains(ev.target)
        && !el['chip-source'].contains(ev.target)) {
      toggleSourcePanel(false);
    }
    const mode = el['mode-panel'];
    if (!mode.hidden && !mode.contains(ev.target)
        && !el['chip-mode'].contains(ev.target)) {
      toggleModePanel(false);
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

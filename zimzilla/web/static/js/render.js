/* render.js — the DOM. Everything that paints, and nothing that decides.
 *
 * The renderer is deliberately dumb: it reads `state` and writes elements. All
 * the decisions — what a tool call means, what a finding is, whether a turn is
 * running — were made by the engine and arrived as events.
 *
 * The one performance rule that matters here: a streaming answer appends to a
 * single text node rather than re-rendering the message. `setStream()` is
 * called 30 times a second and does one `textContent` write.
 */

import { state, transcript } from './store.js';
import {
  enterMessage, enterToolCard, setGauge, countTo, flash, switchTab,
} from './anim.js';

const $ = (id) => document.getElementById(id);

/* ── small helpers ──────────────────────────────────────────────────────── */

export function esc(text) {
  return String(text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function fmtNum(n) {
  n = Number(n) || 0;
  if (n >= 1_000_000) return (n / 1_000_000).toFixed(1) + 'M';
  if (n >= 1_000) return (n / 1_000).toFixed(1) + 'k';
  return String(Math.round(n));
}

function fmtCost(c) {
  c = Number(c) || 0;
  return '$' + c.toFixed(4);
}

/* A very small markdown pass: fenced code, inline code, bold, italic, links.
 * Deliberately not a full parser — the transcript is a terminal, and a
 * half-correct markdown renderer is worse than a predictable one. */
export function renderMarkdown(text) {
  const blocks = [];
  let out = esc(text).replace(/```(\w*)\n?([\s\S]*?)```/g, (_m, lang, body) => {
    blocks.push(`<pre><code>${body.replace(/\n$/, '')}</code></pre>`);
    return `\u0000${blocks.length - 1}\u0000`;
  });
  out = out
    .replace(/`([^`\n]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|\s)\*([^*\n]+)\*/g, '$1<em>$2</em>')
    .replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" rel="noopener">$1</a>');
  out = out.replace(/\u0000(\d+)\u0000/g, (_m, i) => blocks[Number(i)]);
  return out;
}

/* ── the transcript ─────────────────────────────────────────────────────── */

const el = {};

export function cacheElements() {
  const ids = [
    'transcript', 'input', 'btn-send', 'btn-stop', 'btn-cancel', 'btn-clear',
    'btn-compact', 'composer',
    'sessions', 'session-list', 'btn-new-session', 'todos', 'activity',
    'todo-count', 'todo-bar-fill',
    'gauge-fill', 'gauge-pct', 'gauge-used', 'gauge-window',
    'stat-turns', 'stat-in', 'stat-out', 'stat-cost',
    'scope-guard', 'scope-workdir', 'scope-source',
    'chip-mode', 'chip-mode-label', 'chip-model', 'chip-model-label',
    'chip-source', 'chip-source-label', 'chip-source-dot',
    'chip-effort', 'chip-effort-label', 'btn-theme', 'btn-rain',
    'theme-panel', 'theme-grid', 'theme-close', 'theme-custom-input',
    'theme-custom-apply', 'model-panel', 'model-list', 'model-close',
    'model-custom-input', 'model-custom-apply',
    'source-panel', 'source-list', 'source-close', 'source-key',
    'source-key-label', 'source-key-hint', 'source-key-input',
    'source-key-save',
    'mode-panel', 'mode-list', 'mode-close',
    'perm-modal', 'perm-tool', 'perm-radius',
    'perm-body', 'perm-yes', 'perm-no', 'perm-always',
    'palette', 'palette-input', 'palette-list',
    'stage-state', 'pulse-dot', 'brand-ver', 'rain', 'btn-term',
  ];
  for (const id of ids) el[id] = $(id);
  return el;
}

export function getEl(id) { return el[id]; }

/* ── messages ───────────────────────────────────────────────────────────── */

export function appendMessage(msg) {
  const box = el.transcript;
  removeSplash();
  const node = document.createElement('div');
  node.className = `msg msg-${msg.role}`;
  if (msg.role === 'user') {
    node.textContent = msg.text;
  } else if (msg.role === 'assistant') {
    node.innerHTML = renderMarkdown(msg.text || '');
  } else if (msg.role === 'reasoning') {
    node.textContent = msg.text || '';
  } else if (msg.role === 'sys') {
    node.textContent = msg.text || '';
    if (msg.level) node.classList.add(msg.level);
  }
  box.appendChild(node);
  enterMessage(node);
  scrollToBottom();
  return node;
}

export function appendToolCard(call) {
  const box = el.transcript;
  removeSplash();
  const node = document.createElement('div');
  node.className = 'tool-card running';
  node.dataset.toolId = call.id || '';
  node.innerHTML = `
    <div class="tool-head">
      <span class="tool-name">${esc(call.name)}</span>
      <span class="tool-summary">${esc(call.summary || '')}</span>
      <span class="tool-status">RUNNING</span>
    </div>
    <div class="tool-body"></div>`;
  box.appendChild(node);
  enterToolCard(node);
  scrollToBottom();
  return node;
}

export function finishToolCard(call) {
  const box = el.transcript;
  let node = call.id
    ? box.querySelector(`.tool-card[data-tool-id="${CSS.escape(call.id)}"]`)
    : null;
  if (!node) {
    // No matching card (a result whose call was never shown). Make one so the
    // output is not lost.
    node = appendToolCard({ name: call.name, summary: '', id: call.id });
  }
  node.classList.remove('running');
  node.classList.toggle('error', !!call.is_error);
  const status = node.querySelector('.tool-status');
  if (status) status.textContent = call.is_error ? 'ERROR' : 'DONE';
  const body = node.querySelector('.tool-body');
  if (body) {
    if (call.diff) {
      body.classList.add('diff');
      body.innerHTML = renderDiff(call.diff);
    } else {
      body.textContent = call.output || '';
    }
  }
  scrollToBottom();
}

/* A turn that was interrupted leaves its last tool card saying RUNNING for
 * ever: the result never arrives, because the call was cancelled. A card that
 * claims to be running on a session that is idle is a lie the operator has to
 * read past every time they scroll back. */
export function abandonRunningTools() {
  for (const node of el.transcript.querySelectorAll('.tool-card.running')) {
    node.classList.remove('running');
    node.classList.add('abandoned');
    const status = node.querySelector('.tool-status');
    if (status) status.textContent = 'STOPPED';
  }
}

function renderDiff(diff) {
  return String(diff).split('\n').map((line) => {
    const safe = esc(line);
    if (line.startsWith('+')) return `<span class="add">${safe}</span>`;
    if (line.startsWith('-')) return `<span class="del">${safe}</span>`;
    if (line.startsWith('@@')) return `<span class="hunk">${safe}</span>`;
    return safe;
  }).join('\n');
}

/* ── the streaming answer ───────────────────────────────────────────────── */

let streamNode = null;
let streamText = '';

export function beginStream() {
  streamText = '';
  removeSplash();
  streamNode = document.createElement('div');
  streamNode.className = 'msg msg-assistant streaming';
  el.transcript.appendChild(streamNode);
  enterMessage(streamNode);
}

export function pushStream(delta) {
  if (!streamNode) beginStream();
  streamText += delta;
  // One textContent write per frame. The markdown pass runs on turn end, not
  // on every delta — parsing markdown 30 times a second is the single most
  // expensive thing a naive transcript does.
  streamNode.textContent = streamText;
  scrollToBottom();
}

export function endStream() {
  if (!streamNode) return;
  streamNode.classList.remove('streaming');
  streamNode.innerHTML = renderMarkdown(streamText);
  streamNode = null;
  streamText = '';
  scrollToBottom();
}

export function hasStream() { return streamNode !== null; }

/* ── reasoning ──────────────────────────────────────────────────────────── */

let reasonNode = null;
let reasonText = '';

export function beginReasoning() {
  reasonText = '';
  removeSplash();
  reasonNode = document.createElement('div');
  reasonNode.className = 'msg msg-reasoning';
  el.transcript.appendChild(reasonNode);
  enterMessage(reasonNode);
}

export function pushReasoning(delta) {
  if (!reasonNode) beginReasoning();
  reasonText += delta;
  reasonNode.textContent = reasonText;
  scrollToBottom();
}

export function endReasoning() {
  reasonNode = null;
  reasonText = '';
}

/* ── scrolling ──────────────────────────────────────────────────────────── */

let scrollPending = false;

export function scrollToBottom() {
  if (scrollPending) return;
  scrollPending = true;
  requestAnimationFrame(() => {
    scrollPending = false;
    const box = el.transcript;
    // Only auto-scroll when the operator is already near the bottom. Yanking
    // the view down while they are reading back through a transcript is the
    // single most annoying thing a chat UI does.
    const near = box.scrollHeight - box.scrollTop - box.clientHeight < 220;
    if (near) box.scrollTop = box.scrollHeight;
  });
}

export function clearTranscriptView() {
  el.transcript.innerHTML = '';
  streamNode = null;
  reasonNode = null;
  renderSplash();
}

/* The empty-transcript splash: what the operator sees before the first turn.
 * It is a real element rather than a CSS ::before so the hints are clickable
 * and the whole thing can be removed the moment a message lands. */
export function renderSplash() {
  if (el.transcript.children.length) return;
  const box = document.createElement('div');
  box.className = 'splash';
  box.id = 'splash';
  box.innerHTML = `
    <div class="splash-mark">ZIMZILLA</div>
    <div class="splash-line">AI harness · online</div>
    <div class="splash-hints">
      <button class="splash-hint" data-cmd="/help">/help</button>
      <button class="splash-hint" data-cmd="/mode">/mode</button>
      <button class="splash-hint" data-cmd="/theme">/theme</button>
      <button class="splash-hint" data-cmd="/cost">/cost</button>
      <button class="splash-hint" data-cmd="/limits">/limits</button>
    </div>`;
  el.transcript.appendChild(box);
  for (const btn of box.querySelectorAll('.splash-hint')) {
    btn.onclick = () => window.__zim.runCommand(btn.dataset.cmd);
  }
}

export function removeSplash() {
  const splash = document.getElementById('splash');
  if (splash) splash.remove();
}

/* ── the rails ──────────────────────────────────────────────────────────── */

export function renderSessions() {
  const tabs = el.sessions;
  const list = el['session-list'];
  tabs.innerHTML = '';
  list.innerHTML = '';

  for (const s of state.sessions) {
    const active = s.uid === state.active;

    const tab = document.createElement('button');
    tab.className = 'session-tab' + (active ? ' active' : '')
      + (s.state === 'busy' ? ' busy' : '')
      + (s.state === 'hacking' ? ' hacking' : '');
    tab.innerHTML = `<span class="tab-dot"></span><span>${esc(s.name)}</span>`;
    tab.onclick = () => window.__zim.switchSession(s.uid);
    tabs.appendChild(tab);

    const row = document.createElement('li');
    row.className = active ? 'active' : '';
    row.innerHTML = `
      <span class="sess-name">${esc(s.name)}</span>
      <span class="dim">${esc(s.mode)}</span>
      <button class="sess-close" title="close">×</button>`;
    row.onclick = (ev) => {
      if (ev.target.classList.contains('sess-close')) {
        window.__zim.closeSession(s.uid);
      } else {
        window.__zim.switchSession(s.uid);
      }
    };
    list.appendChild(row);
  }
}

/* The todo panel. The model owns this list — it sets items when it starts a
 * complex task and flips them to done as it finishes — so the panel is the
 * operator's only view of what a long turn is actually doing. A one-line
 * strike-through list says "some things are done"; a card per item with a
 * checkbox, the note the model attached and a progress bar says *what* is
 * done and *what was found*, which is the difference between a progress
 * indicator and a report.
 *
 * The first pending item is the one being worked on, so it is marked: the
 * model works the list in order, and the operator reading the panel wants to
 * know where it is, not just how far it got. */
export function renderTodos() {
  const box = el.todos;
  box.innerHTML = '';
  const items = state.todos || [];
  const done = items.filter((t) => t.status === 'done').length;
  const total = items.length;

  const count = el['todo-count'];
  if (count) {
    count.innerHTML = total
      ? `<b>${done}</b>/${total}`
      : '0/0';
  }
  const bar = el['todo-bar-fill'];
  if (bar) bar.style.width = total ? `${(done / total) * 100}%` : '0%';

  if (!total) {
    box.innerHTML = '<li class="empty">—</li>';
    return;
  }

  // The first pending item is the one in flight. `active` is a view fact, not
  // a status the model sets: the list is worked top to bottom.
  let activeSeen = false;
  for (const t of items) {
    const isDone = t.status === 'done';
    const isActive = !isDone && !activeSeen;
    if (isActive) activeSeen = true;

    const li = document.createElement('li');
    li.className = 'todo-item'
      + (isDone ? ' done' : '')
      + (isActive ? ' active' : '');
    li.title = t.todo || '';

    const box_ = document.createElement('span');
    box_.className = 'todo-box';
    box_.textContent = isDone ? '✓' : '';
    li.appendChild(box_);

    const body = document.createElement('span');
    body.className = 'todo-body';

    const text = document.createElement('span');
    text.className = 'todo-text';
    text.textContent = t.todo || '';
    body.appendChild(text);

    if (t.note) {
      const note = document.createElement('span');
      note.className = 'todo-note';
      note.textContent = t.note;
      body.appendChild(note);
    }
    li.appendChild(body);

    if (t.id) {
      const id = document.createElement('span');
      id.className = 'todo-id';
      id.textContent = t.id;
      li.appendChild(id);
    }
    box.appendChild(li);
  }
}

export function renderActivity() {
  const box = el.activity;
  box.innerHTML = '';
  if (!state.activity.length) {
    box.innerHTML = '<li class="empty">—</li>';
    return;
  }
  for (const a of state.activity.slice(0, 40)) {
    const li = document.createElement('li');
    if (a.kind) li.classList.add(a.kind);
    li.innerHTML = `<span class="act-time">${esc(a.time)}</span>`
      + `<span class="act-text">${esc(a.text)}</span>`;
    box.appendChild(li);
  }
}

export function renderGauge() {
  const used = state.usage.context || 0;
  const window = state.contextWindow || 0;
  const pct = window ? Math.min(100, (used / window) * 100) : 0;
  setGauge(el['gauge-fill'], pct);
  el['gauge-pct'].textContent = String(Math.round(pct));
  el['gauge-used'].textContent = fmtNum(used);
  el['gauge-window'].textContent = window ? fmtNum(window) : '—';
}

export function renderStats() {
  countTo(el['stat-turns'], Number(el['stat-turns'].textContent) || 0,
    state.usage.turns || 0);
  el['stat-in'].textContent = fmtNum(state.usage.input);
  el['stat-out'].textContent = fmtNum(state.usage.output);
  el['stat-cost'].textContent = fmtCost(state.usage.cost);
}

export function renderChips() {
  const mode = state.modes[state.mode] || { label: state.mode.toUpperCase() };
  el['chip-mode-label'].textContent = mode.label;
  el['chip-mode'].classList.toggle('loud',
    ['danger', 'uncensored', 'blackhat', 'zim'].includes(state.mode));
  el['chip-model-label'].textContent = state.model || '—';
  el['chip-effort-label'].textContent = 'effort ' + (state.effort || 'off');
  el['brand-ver'].textContent = state.version ? 'v' + state.version : '';
  el['scope-guard'].textContent = state.scopeArmed ? 'ARMED' : 'unarmed';
  el['scope-workdir'].textContent = state.workdir || '—';
  el['scope-workdir'].title = state.workdir || '';
  el['scope-source'].textContent = state.sourceLabel || state.source || '—';
  renderSourceChip();
}

/* The upstream chip: the name of the route the session is on, and a dot that
 * says whether it has a credential. A source with no key is still a source you
 * can pick — the click opens the key box — so the dot is the only thing that
 * has to say "this one will ask you for something". */
export function renderSourceChip() {
  const chip = el['chip-source'];
  if (!chip) return;
  const label = state.sourceLabel || state.source || '—';
  el['chip-source-label'].textContent = label;
  chip.title = `upstream — ${label}`;
  const row = (state.sources || []).find((s) => s.key === state.source);
  const hasKey = row ? !!row.has_key : true;
  chip.classList.toggle('ready', hasKey);
  chip.classList.toggle('nokey', !hasKey);
}

/* The stage state, and the two controls that only exist while a turn runs.
 *
 * The stop button is the composer's, not the stage head's: it is where the
 * operator's hand already is, and it is the same gesture as Ctrl+C. The
 * `cancel` button in the stage head stays — it is the one that is visible
 * when the composer is scrolled out of view on a short window. */
export function renderStageState() {
  const busy = state.busy;
  el['stage-state'].textContent = busy ? 'WORKING' : 'IDLE';
  el['pulse-dot'].classList.toggle('busy', busy);
  el['btn-cancel'].hidden = !busy;
  if (el['btn-stop']) el['btn-stop'].hidden = !busy;
  if (el.composer) el.composer.classList.toggle('busy', busy);
}

/* ── the theme ──────────────────────────────────────────────────────────── */

export function applyPalette(palette) {
  if (!palette) return;
  const root = document.documentElement;
  for (const [key, value] of Object.entries(palette)) {
    if (key === 'name') continue;
    root.style.setProperty(`--${key}`, value);
  }
  root.dataset.theme = palette.name || 'custom';
}

export function renderThemeGrid() {
  const grid = el['theme-grid'];
  grid.innerHTML = '';
  const curated = state.themes.filter((t) => t !== 'system');
  const colours = {
    green: '#00ff41', amber: '#ffb000', cyan: '#00ffd5',
  };
  for (const name of curated) {
    const btn = document.createElement('button');
    btn.className = 'theme-swatch' + (state.theme === name ? ' active' : '');
    const colour = colours[name] || '#00ff41';
    btn.innerHTML = `<span class="swatch-dot" style="background:${colour};color:${colour}"></span>`
      + `<span>${esc(name)}</span>`;
    btn.onclick = () => window.__zim.setTheme(name);
    grid.appendChild(btn);
  }
  // `system` is offered first, before the colours: it is the one entry that
  // is not a fixed palette but "whatever the desktop is using", and burying it
  // among the colour names would read as one more colour. Its dot is the
  // palette it would actually paint, so the swatch is not a guess.
  if (state.themes.includes('system')) {
    const btn = document.createElement('button');
    btn.className = 'theme-swatch' + (state.theme === 'system' ? ' active' : '');
    const dot = state.systemSwatch || state.palette?.primary || '#00ff41';
    btn.innerHTML = `<span class="swatch-dot" style="background:${dot};color:${dot}"></span>`
      + '<span>system</span>';
    btn.title = 'the desktop theme — read from the terminal palette';
    btn.onclick = () => window.__zim.setTheme('system');
    grid.appendChild(btn);
  }
  for (const name of state.themeSuggestions.slice(0, 9)) {
    if (curated.includes(name)) continue;
    const btn = document.createElement('button');
    btn.className = 'theme-swatch' + (state.theme === name ? ' active' : '');
    btn.innerHTML = `<span class="swatch-dot" style="background:${name};color:${name}"></span>`
      + `<span>${esc(name)}</span>`;
    btn.onclick = () => window.__zim.setTheme(name);
    grid.appendChild(btn);
  }
}

/* ── the model picker ───────────────────────────────────────────────────── */

/* One button per model the active upstream serves. The list is the engine's
 * (`/model` with no argument), not a hardcoded one: a model the upstream does
 * not know is a 404 at request time, not a switch. */
export function renderModelList(models, current) {
  const list = el['model-list'];
  list.innerHTML = '';
  if (!models || !models.length) {
    const empty = document.createElement('div');
    empty.className = 'model-empty';
    empty.textContent = 'no models reported for this source';
    list.appendChild(empty);
    return;
  }
  for (const name of models) {
    const active = name === current;
    const btn = document.createElement('button');
    btn.className = 'model-row' + (active ? ' active' : '');
    btn.type = 'button';
    btn.title = name;
    btn.innerHTML = `<span class="model-mark">${active ? '◉' : '○'}</span>`
      + `<span class="model-name">${esc(name)}</span>`;
    btn.onclick = () => window.__zim.setModel(name);
    list.appendChild(btn);
  }
  // A gateway can serve hundreds of ids and the live one is rarely the first.
  // Opening the panel at the top of a 456-row list means the operator has to
  // hunt for the model they are actually on, so the active row is scrolled to
  // — `nearest` keeps the list where it is when the row is already visible.
  const on = list.querySelector('.model-row.active');
  if (on) on.scrollIntoView({ block: 'nearest' });
}

/* A one-line note in place of the model list — the panel's own way of saying
 * "nothing to show, and here is why". The transcript is the wrong place for
 * it: the operator is looking at the panel. */
export function renderModelNote(text) {
  const list = el['model-list'];
  list.innerHTML = '';
  const note = document.createElement('div');
  note.className = 'model-empty';
  note.textContent = text;
  list.appendChild(note);
}

/* Whether the model panel is showing any models. A failed refresh asks this
 * before replacing the list with an error: a gateway that timed out must not
 * wipe a list that is already on screen. */
export function modelListHasRows() {
  return !!el['model-list'].querySelector('.model-row');
}

/* ── the upstream picker ────────────────────────────────────────────────── */

/* One button per upstream this machine can switch to. The list is the engine's
 * (`/source` with no argument), not a hardcoded one: which sources exist, which
 * have a key and which is live are all facts only the engine has.
 *
 * A row with no key is not disabled — clicking it opens the key box under the
 * list, because "I want to use this one" and "I have not set it up yet" are
 * two steps of one intention, and a greyed-out row would make the operator go
 * find a command instead. */
export function renderSourceList(sources, current) {
  const list = el['source-list'];
  list.innerHTML = '';
  if (!sources || !sources.length) {
    const empty = document.createElement('div');
    empty.className = 'model-empty';
    empty.textContent = 'no upstreams available';
    list.appendChild(empty);
    return;
  }
  for (const s of sources) {
    const active = s.key === current;
    const btn = document.createElement('button');
    btn.className = 'source-row' + (active ? ' active' : '')
      + (s.has_key ? '' : ' nokey');
    btn.type = 'button';
    btn.dataset.source = s.key;
    btn.title = s.has_key
      ? `${s.label} — ${s.kind}`
      : `${s.label} — no key yet${s.setup ? ' · ' + s.setup : ''}`;
    btn.innerHTML = `<span class="source-mark">${active ? '◉' : '○'}</span>`
      + `<span class="source-name">${esc(s.label)}</span>`
      + (s.has_key ? '' : '<span class="source-keymark">no key</span>')
      + `<span class="source-kind">${esc(s.kind)}</span>`;
    btn.onclick = () => window.__zim.pickSource(s.key);
    list.appendChild(btn);
  }
  // The live upstream is ranked wherever LAUNCH_ORDER puts it, which is not
  // always the top: open the panel showing the row that is actually in force.
  const on = list.querySelector('.source-row.active');
  if (on) on.scrollIntoView({ block: 'nearest' });
}

/* The key box under the list. Shown for a source with no credential, and
 * hidden again the moment one is saved or another row is picked. */
export function showSourceKey(source) {
  const box = el['source-key'];
  if (!source) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  el['source-key-label'].textContent = source.label || source.key;
  el['source-key-hint'].textContent = source.setup || '';
  el['source-key-input'].value = '';
  el['source-key-input'].placeholder = source.setup
    ? `paste the key — ${source.setup}`
    : 'paste the API key';
  el['source-key-input'].focus();
}

/* ── the mode picker ────────────────────────────────────────────────────── */

/* One button per agent mode. The list is the engine's (`/mode` with no
 * argument) — which modes exist and what each one does is a fact only the
 * engine has, and a hardcoded list here would be a list that goes stale the
 * day a mode is added.
 *
 * The loud modes are the ones that change the posture of the whole session:
 * they are marked in red, because a mode that says "no questions" is a mode
 * the operator should be able to see they are in from across the room. */
const LOUD_MODES = ['danger', 'uncensored', 'blackhat', 'zim'];

export function renderModeList(modes, current) {
  const list = el['mode-list'];
  list.innerHTML = '';
  const entries = Object.entries(modes || {});
  if (!entries.length) {
    const empty = document.createElement('div');
    empty.className = 'model-empty';
    empty.textContent = 'no modes reported';
    list.appendChild(empty);
    return;
  }
  for (const [name, spec] of entries) {
    const active = name === current;
    const loud = LOUD_MODES.includes(name);
    const btn = document.createElement('button');
    btn.className = 'mode-row' + (active ? ' active' : '')
      + (loud ? ' loud' : '');
    btn.type = 'button';
    btn.dataset.mode = name;
    btn.title = spec.blurb || name;
    btn.innerHTML = `<span class="mode-mark">${active ? '◉' : '○'}</span>`
      + `<span class="mode-name">${esc(spec.label || name)}</span>`
      + `<span class="mode-blurb">${esc(spec.blurb || '')}</span>`;
    btn.onclick = () => window.__zim.setMode(name);
    list.appendChild(btn);
  }
  const on = list.querySelector('.mode-row.active');
  if (on) on.scrollIntoView({ block: 'nearest' });
}

/* ── the permission modal ───────────────────────────────────────────────── */

let permResolve = null;

export function showPermission(payload) {
  el['perm-tool'].textContent = payload.name || '—';
  el['perm-radius'].textContent = payload.radius || '';
  const preview = payload.preview;
  el['perm-body'].textContent = preview
    ? `${preview.title || ''}\n\n${preview.body || ''}`.trim()
    : JSON.stringify(payload.args || {}, null, 2);
  el['perm-modal'].hidden = false;
  return new Promise((resolve) => { permResolve = resolve; });
}

export function answerPermission(decision) {
  el['perm-modal'].hidden = true;
  if (permResolve) {
    permResolve(decision);
    permResolve = null;
  }
}

/* ── the command palette ────────────────────────────────────────────────── */

let paletteItems = [];
let paletteIndex = 0;

export function openPalette(items) {
  paletteItems = items;
  paletteIndex = 0;
  el['palette'].hidden = false;
  el['palette-input'].value = '';
  el['palette-input'].focus();
  renderPalette('');
}

export function closePalette() {
  el['palette'].hidden = true;
}

export function renderPalette(query) {
  const q = query.trim().toLowerCase();
  const list = el['palette-list'];
  list.innerHTML = '';
  const filtered = paletteItems.filter((it) =>
    !q || it.cmd.toLowerCase().includes(q) || it.desc.toLowerCase().includes(q));
  paletteIndex = Math.min(paletteIndex, Math.max(0, filtered.length - 1));
  filtered.forEach((it, i) => {
    const li = document.createElement('li');
    if (i === paletteIndex) li.classList.add('sel');
    li.innerHTML = `<span class="pal-cmd">${esc(it.cmd)}</span>`
      + `<span class="pal-desc">${esc(it.desc)}</span>`;
    li.onclick = () => { closePalette(); window.__zim.runCommand(it.cmd); };
    list.appendChild(li);
  });
  return filtered;
}

export function paletteMove(delta) {
  const items = [...el['palette-list'].children];
  if (!items.length) return;
  paletteIndex = (paletteIndex + delta + items.length) % items.length;
  items.forEach((li, i) => li.classList.toggle('sel', i === paletteIndex));
  items[paletteIndex].scrollIntoView({ block: 'nearest' });
}

export function palettePick() {
  const items = [...el['palette-list'].children];
  const chosen = items[paletteIndex];
  if (!chosen) return;
  const cmd = chosen.querySelector('.pal-cmd').textContent;
  closePalette();
  window.__zim.runCommand(cmd);
}

/* ── the composer ───────────────────────────────────────────────────────── */

export function autoGrow() {
  const ta = el.input;
  ta.style.height = 'auto';
  ta.style.height = Math.min(200, ta.scrollHeight) + 'px';
}

export function setInputDisabled(disabled) {
  el.input.disabled = disabled;
}

export function focusInput() {
  el.input.focus();
}

export function flashPanel(node) {
  flash(node);
}

export function animateTab(node) {
  switchTab(node);
}

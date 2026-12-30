/* panes.js — the workbench: the pentest browser and the RCE shell.
 *
 * The TUI has two panes that are *views* onto the objects the model's tools
 * drive: one browser, one journal, one shell. The web front-end had neither,
 * so a `pb_open` ran in the background and the operator saw a tool card and
 * nothing else — the difference between watching an engagement and reading
 * about one afterwards.
 *
 * This module is the view. It owns no browser and no shell: it paints what the
 * engine sends (`pentest_event`, `rce_event`, and the snapshots in `state`),
 * and it sends the operator's own clicks and commands back as ops. The model
 * and the operator land in the same journal, in one order, against one page —
 * which is the whole point, and the reason nothing here keeps its own copy of
 * what happened.
 *
 * The screenshot is the input device. The picture is drawn with the mark
 * numbers already on it, so what the operator sees is exactly what the model
 * sees; clicking it maps the click back to a page pixel through the viewport
 * the shot was taken at, and sends `pentest_act`.
 */

import { state } from './store.js';

const $ = (id) => document.getElementById(id);

/* ── the element map ────────────────────────────────────────────────────── */

const el = {};

export function cachePaneElements() {
  const ids = [
    'workbench', 'wb-tabs', 'wb-tab-pentest', 'wb-tab-rce',
    'wb-dot-pentest', 'wb-dot-rce', 'wb-close',
    'wb-pane-pentest', 'wb-pane-rce',
    'pb-url', 'pb-go', 'pb-reload', 'pb-close', 'pb-status', 'pb-marks',
    'pb-rules', 'pb-shot', 'pb-empty', 'pb-img', 'pb-hint', 'pb-journal',
    'rce-sessions', 'rce-journal', 'rce-cmd', 'rce-run', 'rce-prompt',
    'btn-workbench',
  ];
  for (const id of ids) el[id] = $(id);
  return el;
}

export function getPaneEl(id) { return el[id]; }

/* ── the drawer ─────────────────────────────────────────────────────────── */

/* Which pane the drawer is showing. Kept here rather than in the store: it is
 * a view preference, not a fact about the session, and nothing outside this
 * module needs to read it. */
let activePane = 'pentest';

export function isOpen() {
  return el.workbench && !el.workbench.hidden;
}

export function openWorkbench(pane) {
  if (!el.workbench) return;
  if (pane) activePane = pane;
  el.workbench.hidden = false;
  showPane(activePane);
  el['btn-workbench'].classList.add('active');
  // The body gives up the drawer's width, so the composer and the send button
  // stay reachable while the pane is open.
  document.documentElement.classList.add('wb-open');
}

export function closeWorkbench() {
  if (!el.workbench) return;
  el.workbench.hidden = true;
  el['btn-workbench'].classList.remove('active');
  document.documentElement.classList.remove('wb-open');
}

export function toggleWorkbench(pane) {
  if (isOpen() && (!pane || pane === activePane)) closeWorkbench();
  else openWorkbench(pane);
}

export function showPane(pane) {
  activePane = pane === 'rce' ? 'rce' : 'pentest';
  const pentest = activePane === 'pentest';
  el['wb-pane-pentest'].hidden = !pentest;
  el['wb-pane-rce'].hidden = pentest;
  el['wb-tab-pentest'].classList.toggle('active', pentest);
  el['wb-tab-rce'].classList.toggle('active', !pentest);
}

/* ── the pentest browser ────────────────────────────────────────────────── */

/* The journal is append-only and the pane is a log, so an event is one
 * `appendChild` rather than a re-render of the whole list. A busy page fires
 * dozens of `net` events a second; rebuilding the list on each one is the
 * single most expensive thing a naive pane does. */
const PB_GLYPH = {
  net: '·', console: '!', dialog: '◈', nav: '→', action: '▸',
  blocked: '⛔', tamper: '✎', session: '◈',
};

let pbSeq = 0;
let pbShotUrl = '';

function pbLine(ev) {
  const kind = ev.kind || '';
  const source = ev.source || '';
  const glyph = PB_GLYPH[kind] || '·';
  const row = document.createElement('div');
  row.className = `pb-ev ${kind}`;
  row.dataset.seq = String(ev.seq || '');

  const g = document.createElement('span');
  g.className = 'pb-glyph';
  g.textContent = glyph;
  row.appendChild(g);

  const body = document.createElement('span');
  body.className = 'pb-body';
  body.textContent = pbText(ev);
  row.appendChild(body);

  if (source) {
    const src = document.createElement('span');
    src.className = `pb-src ${source}`;
    src.textContent = source;
    row.appendChild(src);
  }
  return row;
}

/* One journal event as one line of text. The shape follows the TUI's pane so
 * the two read the same: a request is `GET /path 200 json 4.2K`, an action is
 * the sentence the session recorded. */
function pbText(ev) {
  const kind = ev.kind || '';
  if (kind === 'net') {
    const bits = [ev.method || '?'];
    bits.push(pathOf(ev.url || ''));
    bits.push(String(ev.status || '···'));
    const mime = String(ev.mime || '').split(';')[0].split('/').pop();
    if (mime) bits.push(mime.slice(0, 10));
    if (ev.size) bits.push(sizeOf(ev.size));
    if (ev.error && ev.text) bits.push(ev.text.slice(0, 40));
    return bits.join('  ');
  }
  if (kind === 'nav') return ev.url || '';
  if (kind === 'blocked') return `${ev.text || 'blocked'}  ${pathOf(ev.url || '')}`;
  return ev.text || ev.url || '';
}

function pathOf(url) {
  try {
    const u = new URL(url);
    return (u.pathname || '/') + (u.search || '');
  } catch (e) {
    return url;
  }
}

function sizeOf(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + 'B';
  if (n < 1024 * 1024) return Math.round(n / 1024) + 'K';
  return (n / 1024 / 1024).toFixed(1) + 'M';
}

function pbAppend(ev) {
  const box = el['pb-journal'];
  if (!box) return;
  const seq = Number(ev.seq) || 0;
  if (seq && seq <= pbSeq) return;
  if (seq) pbSeq = seq;
  box.appendChild(pbLine(ev));
  // A long engagement is thousands of lines. Keep the tail: the newest is what
  // the operator is reading, and an unbounded log is a memory leak with a slow
  // fuse.
  while (box.children.length > 600) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

/* The picture. The URL carries a cache-buster because the server answers
 * `no-store` but the browser will still reuse an <img> whose src is unchanged
 * — and a screenshot that does not change when the page did is a pane that
 * lies. */
export function setShot(shot) {
  const img = el['pb-img'];
  const empty = el['pb-empty'];
  if (!img) return;
  if (!shot) {
    img.hidden = true;
    if (empty) empty.hidden = false;
    return;
  }
  const url = `/api/shot?session=${encodeURIComponent(state.active)}&t=${Date.now()}`;
  pbShotUrl = url;
  img.onload = () => {
    img.hidden = false;
    if (empty) empty.hidden = true;
    img.classList.remove('busy');
  };
  img.onerror = () => {
    // A shot that is gone from disk is not an error worth a modal: the pane
    // falls back to the placeholder and the next action takes a new one.
    img.hidden = true;
    if (empty) empty.hidden = false;
    img.classList.remove('busy');
  };
  img.classList.add('busy');
  img.src = url;
}

export function renderPentest(snap) {
  if (!snap) return;
  const alive = !!snap.alive;
  el['pb-status'].textContent = alive
    ? (snap.status ? `HTTP ${snap.status}` : 'open')
    : 'no browser';
  el['pb-marks'].textContent = `${snap.marks || 0} marks`;
  const rules = snap.rules || [];
  el['pb-rules'].textContent = rules.length
    ? `${rules.length} tamper rule${rules.length === 1 ? '' : 's'}`
    : 'no tamper rules';
  if (snap.url && document.activeElement !== el['pb-url']) {
    el['pb-url'].value = snap.url;
  }
  el['wb-dot-pentest'].classList.toggle('live', alive);
  if (snap.shot) setShot(snap.shot);
  // The journal is replayed from the snapshot only when the pane has nothing
  // in it: a snapshot arrives on open and on every session switch, and
  // appending it to a journal that is already painted would duplicate it.
  if (Array.isArray(snap.events) && snap.events.length) {
    const box = el['pb-journal'];
    if (!box.children.length) {
      pbSeq = 0;
      for (const ev of snap.events) pbAppend(ev);
    }
  }
}

/* One live event from the session's journal. */
export function pentestEvent(ev) {
  if (!ev) return;
  pbAppend(ev);
  if (ev.kind === 'nav' && ev.url) {
    if (document.activeElement !== el['pb-url']) el['pb-url'].value = ev.url;
  }
  if (ev.kind === 'net' && ev.status) {
    el['pb-status'].textContent = `HTTP ${ev.status}`;
  }
  if (ev.kind === 'session' || ev.kind === 'action') {
    el['wb-dot-pentest'].classList.add('live');
  }
}

/* A click on the picture is a click on the page. The image is scaled to the
 * pane's width, so the click has to be divided by that scale to become a page
 * pixel — a click that is not divided is a click on the wrong element, which
 * is worse than no click at all. */
export function shotClick(ev) {
  const img = el['pb-img'];
  if (!img || img.hidden) return;
  const rect = img.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const vp = state.pentestViewport || { width: 1280, height: 800 };
  const x = Math.round((ev.clientX - rect.left) * (vp.width / rect.width));
  const y = Math.round((ev.clientY - rect.top) * (vp.height / rect.height));
  if (x < 0 || y < 0 || x > vp.width || y > vp.height) return;
  window.__zim.pentestAct({ action: 'click', x, y });
}

/* ── the RCE shell ──────────────────────────────────────────────────────── */

const RCE_GLYPH = {
  command: '❯', result: '·', error: '!', session: '◈', probe: '·',
  output: '·',
};

let rceSeq = 0;

function rceLine(ev) {
  const kind = ev.kind || '';
  const source = ev.source || '';
  const row = document.createElement('div');
  row.className = `rce-ev ${kind}` + (ev.error ? ' error' : '');
  row.dataset.seq = String(ev.seq || '');

  if (kind === 'command') {
    const cmd = document.createElement('span');
    cmd.className = 'rce-cmd';
    cmd.textContent = ev.text || ev.command || '';
    row.appendChild(cmd);
    if (source) {
      const tag = document.createElement('span');
      tag.className = `rce-tag ${source}`;
      tag.textContent = source;
      row.appendChild(tag);
    }
    return row;
  }

  if (kind === 'result' || kind === 'probe' || kind === 'output') {
    const out = document.createElement('span');
    out.className = 'rce-out';
    out.textContent = ev.text || '(no output)';
    row.appendChild(out);
    if (kind !== 'output') {
      const tag = document.createElement('span');
      tag.className = 'rce-tag';
      tag.textContent = ev.exit === null || ev.exit === undefined
        ? 'interactive'
        : `exit ${ev.exit}`;
      row.appendChild(tag);
    }
    return row;
  }

  const note = document.createElement('span');
  note.className = 'rce-note';
  note.textContent = `${RCE_GLYPH[kind] || '·'} ${ev.text || ''}`;
  row.appendChild(note);
  if (source && !['model', 'operator', 'system'].includes(source)) {
    const tag = document.createElement('span');
    tag.className = 'rce-tag';
    tag.textContent = source;
    row.appendChild(tag);
  }
  return row;
}

function rceAppend(ev) {
  const box = el['rce-journal'];
  if (!box) return;
  const seq = Number(ev.seq) || 0;
  if (seq && seq <= rceSeq) return;
  if (seq) rceSeq = seq;
  box.appendChild(rceLine(ev));
  while (box.children.length > 600) box.removeChild(box.firstChild);
  box.scrollTop = box.scrollHeight;
}

export function renderRce(snap) {
  if (!snap) return;
  const sessions = snap.sessions || [];
  const box = el['rce-sessions'];
  box.innerHTML = '';
  if (!sessions.length) {
    const empty = document.createElement('span');
    empty.className = 'rce-empty';
    empty.textContent = 'no session — the model opens one with rce_connect';
    box.appendChild(empty);
  }
  for (const s of sessions) {
    const btn = document.createElement('button');
    btn.className = 'rce-sess' + (s.id === snap.current ? ' active' : '')
      + (s.active ? '' : ' dead');
    btn.type = 'button';
    btn.title = `${s.id} — ${s.kind} ${s.target || ''}`;
    btn.innerHTML = `<span class="rce-kind">${esc(s.kind || '?')}</span>`
      + `<span>${esc(s.id)}</span>`;
    btn.onclick = () => window.__zim.rceSelect(s.id);
    box.appendChild(btn);
  }
  el['wb-dot-rce'].classList.toggle('live', sessions.some((s) => s.active));
  el['rce-prompt'].textContent = snap.current ? `${snap.current} ❯` : '❯';
  if (Array.isArray(snap.events) && snap.events.length) {
    const log = el['rce-journal'];
    if (!log.children.length) {
      rceSeq = 0;
      for (const ev of snap.events) rceAppend(ev);
    }
  }
}

export function rceEvent(ev) {
  if (!ev) return;
  rceAppend(ev);
  if (ev.kind === 'session') el['wb-dot-rce'].classList.add('live');
}

/* ── switching sessions ─────────────────────────────────────────────────── */

/* A session switch is a different browser and a different shell. The journals
 * are per-session, so the pane's copy of them has to go: appending the new
 * session's snapshot to the old session's log would show one engagement's
 * requests under another's name. */
export function resetPanes() {
  pbSeq = 0;
  rceSeq = 0;
  if (el['pb-journal']) el['pb-journal'].innerHTML = '';
  if (el['rce-journal']) el['rce-journal'].innerHTML = '';
  if (el['rce-sessions']) el['rce-sessions'].innerHTML = '';
  if (el['pb-url']) el['pb-url'].value = '';
  if (el['pb-status']) el['pb-status'].textContent = '—';
  if (el['pb-marks']) el['pb-marks'].textContent = '0 marks';
  if (el['pb-rules']) el['pb-rules'].textContent = 'no tamper rules';
  if (el['pb-img']) {
    el['pb-img'].hidden = true;
    el['pb-img'].removeAttribute('src');
  }
  if (el['pb-empty']) el['pb-empty'].hidden = false;
  el['wb-dot-pentest'].classList.remove('live');
  el['wb-dot-rce'].classList.remove('live');
}

/* ── the dots on the tabs ───────────────────────────────────────────────── */

/* A dot that says "something is happening in here" is the only thing that
 * tells the operator to look at a drawer they have closed. It is set from the
 * snapshot and from the live events, and cleared when the pane is opened. */
export function markSeen(pane) {
  const dot = el[pane === 'rce' ? 'wb-dot-rce' : 'wb-dot-pentest'];
  if (dot) dot.classList.remove('unseen');
}

export function markUnseen(pane) {
  if (isOpen() && activePane === pane) return;
  const dot = el[pane === 'rce' ? 'wb-dot-rce' : 'wb-dot-pentest'];
  if (dot) dot.classList.add('unseen');
}

function esc(text) {
  return String(text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

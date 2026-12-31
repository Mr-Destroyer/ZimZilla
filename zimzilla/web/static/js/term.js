/* term.js — the live terminal: every bash call the model runs, as it runs.
 *
 * The model runs `feroxbuster` and the operator wants to *watch* it. The tool
 * layer reads the command's pipes as they fill and the harness turns each
 * chunk into a `shell_output` event, so this module's whole job is to paint
 * text into a box the moment it arrives.
 *
 * Three things make it a terminal rather than a log:
 *
 *   - **It is append-only.** A scan prints thousands of lines; rebuilding the
 *     box on each chunk is the single most expensive thing a naive pane does.
 *     One `appendChild` per chunk, and the box is capped at the tail.
 *   - **It is coalesced upstream.** The bus merges chunks on a 33 ms tick, so
 *     a command printing a line every millisecond arrives as ~30 frames a
 *     second, not a thousand.
 *   - **It is a record, not a stream.** The harness keeps each shell's output
 *     so far, so a tab that opens mid-scan replays the scan instead of
 *     showing an empty box. That is what `renderShells` is for.
 *
 * The pane is a pop-up, not a drawer: it floats over the transcript, it can be
 * minimised to a title bar, and it does not steal the composer's width. The
 * operator asked to see the command, not to lose the conversation.
 */

import { state } from './store.js';

const $ = (id) => document.getElementById(id);

/* ── the element map ────────────────────────────────────────────────────── */

const el = {};

export function cacheTermElements() {
  const ids = [
    'term', 'term-body', 'term-foot', 'term-label', 'term-count', 'term-dot',
    'term-min', 'term-close',
  ];
  for (const id of ids) el[id] = $(id);
  return el;
}

export function getTermEl(id) { return el[id]; }

/* ── the shells ─────────────────────────────────────────────────────────── */

/* One entry per bash call, keyed by the id the harness assigned. The map is
 * the pane's own copy of what the engine already holds — it exists so a chunk
 * can find the box it belongs in without a DOM query per chunk. */
const shells = new Map();

/* Which shell the pane is showing. The newest one, unless the operator
 * clicked an older one in the tab strip. */
let current = '';

/* How many lines one shell keeps. A feroxbuster scan against a big target
 * prints tens of thousands; the tail is what anyone reads, and an unbounded
 * box is a memory leak with a slow fuse. */
const MAX_LINES = 2000;

/* ── the drawer ─────────────────────────────────────────────────────────── */

export function isOpen() {
  return el.term && !el.term.hidden;
}

export function openTerm() {
  if (!el.term) return;
  el.term.hidden = false;
  el.term.classList.remove('min');
  document.documentElement.classList.add('term-open');
  scrollToEnd();
}

export function closeTerm() {
  if (!el.term) return;
  el.term.hidden = true;
  document.documentElement.classList.remove('term-open');
}

export function toggleTerm() {
  if (isOpen()) closeTerm();
  else openTerm();
}

/* Minimised is not closed: the command is still running and the title bar
 * still says so. It is the difference between "I have seen enough of this
 * scan" and "stop showing me scans". */
export function minimiseTerm() {
  if (!el.term) return;
  el.term.classList.toggle('min');
  if (!el.term.classList.contains('min')) scrollToEnd();
}

/* ── painting one shell ─────────────────────────────────────────────────── */

function shellBox(id) {
  let entry = shells.get(id);
  if (entry) return entry;
  const box = document.createElement('div');
  box.className = 'term-shell';
  box.dataset.id = id;

  const head = document.createElement('div');
  head.className = 'term-cmd';
  const prompt = document.createElement('span');
  prompt.className = 'term-prompt';
  prompt.textContent = '$';
  head.appendChild(prompt);
  const cmd = document.createElement('span');
  cmd.className = 'term-cmd-text';
  head.appendChild(cmd);
  const badge = document.createElement('span');
  badge.className = 'term-badge';
  head.appendChild(badge);
  box.appendChild(head);

  const out = document.createElement('pre');
  out.className = 'term-out';
  box.appendChild(out);

  entry = { box, cmd, badge, out, lines: 0, text: '' };
  shells.set(id, entry);
  return entry;
}

/* The command line, the badge and the output box for one shell. */
function paintHead(entry, shell) {
  entry.cmd.textContent = shell.command || '';
  const running = !!shell.running;
  entry.box.classList.toggle('running', running);
  entry.box.classList.toggle('failed',
    !running && !shell.denied && shell.exit !== null
    && shell.exit !== undefined && shell.exit !== 0);
  entry.box.classList.toggle('denied', !!shell.denied);
  if (running) {
    entry.badge.textContent = 'running';
    entry.badge.className = 'term-badge running';
  } else if (shell.denied) {
    entry.badge.textContent = 'not run';
    entry.badge.className = 'term-badge denied';
  } else if (shell.cancelled) {
    entry.badge.textContent = 'cancelled';
    entry.badge.className = 'term-badge denied';
  } else if (shell.timeout) {
    entry.badge.textContent = 'timeout';
    entry.badge.className = 'term-badge failed';
  } else {
    const code = shell.exit === null || shell.exit === undefined
      ? '?' : shell.exit;
    entry.badge.textContent = `exit ${code}`;
    entry.badge.className = 'term-badge' + (code === 0 ? '' : ' failed');
  }
}

/* Append text to a shell's output box.
 *
 * The text is written as a text node, never as HTML: a command's output is
 * arbitrary bytes from a target, and `innerHTML` on it is an XSS with the
 * operator's own session behind it. */
function appendText(entry, text) {
  if (!text) return;
  entry.text += text;
  const out = entry.out;
  // One text node per chunk, and the box is trimmed from the front when it
  // grows past the cap. `textContent` on a <pre> would re-parse the whole
  // buffer on every chunk — which is the thing this module exists to avoid.
  out.appendChild(document.createTextNode(text));
  entry.lines += (text.match(/\n/g) || []).length;
  while (entry.lines > MAX_LINES && out.firstChild) {
    const first = out.firstChild;
    const dropped = first.textContent || '';
    entry.lines -= (dropped.match(/\n/g) || []).length;
    out.removeChild(first);
  }
}

function scrollToEnd() {
  const body = el['term-body'];
  if (!body) return;
  // Only follow the tail when the operator is already at the bottom. A scan
  // that yanks the view back down while someone is reading line 40 of 4000 is
  // a pane that fights the person using it.
  const near = body.scrollHeight - body.scrollTop - body.clientHeight < 80;
  if (near) body.scrollTop = body.scrollHeight;
}

/* ── the tab strip ──────────────────────────────────────────────────────── */

/* One tab per shell, newest last. A turn that runs six commands is six tabs;
 * clicking one shows that command's output. The strip is rebuilt only when
 * the set of shells changes, not on every chunk. */
function renderTabs() {
  const body = el['term-body'];
  if (!body) return;
  let strip = body.querySelector('.term-tabs');
  if (!strip) {
    strip = document.createElement('div');
    strip.className = 'term-tabs';
    body.insertBefore(strip, body.firstChild);
  }
  strip.innerHTML = '';
  const list = Array.from(shells.values());
  if (list.length < 2) {
    strip.hidden = true;
    return;
  }
  strip.hidden = false;
  for (const [id, entry] of shells) {
    const tab = document.createElement('button');
    tab.type = 'button';
    tab.className = 'term-tab' + (id === current ? ' active' : '')
      + (entry.box.classList.contains('running') ? ' running' : '');
    tab.textContent = shortCommand(entry.cmd.textContent);
    tab.title = entry.cmd.textContent;
    tab.onclick = () => showShell(id);
    strip.appendChild(tab);
  }
}

function shortCommand(text) {
  const one = String(text || '').replace(/\s+/g, ' ').trim();
  if (one.length <= 22) return one || '—';
  return one.slice(0, 21) + '…';
}

/* Show one shell and hide the rest. */
export function showShell(id) {
  if (!shells.has(id)) return;
  current = id;
  for (const [key, entry] of shells) {
    entry.box.hidden = key !== id;
  }
  renderTabs();
  const entry = shells.get(id);
  if (entry) {
    el['term-label'].textContent = 'TERMINAL';
    el['term-foot'].textContent = entry.cmd.textContent || '—';
  }
  scrollToEnd();
}

/* ── the events ─────────────────────────────────────────────────────────── */

/* A bash call started. The pane opens on it: the operator asked to see what
 * the model runs, and a command that runs invisibly is the thing this feature
 * exists to fix. */
export function shellStart(msg) {
  if (!msg || !msg.id) return;
  const entry = shellBox(msg.id);
  paintHead(entry, { command: msg.command, running: true });
  el['term-body'].appendChild(entry.box);
  current = msg.id;
  showShell(msg.id);
  openTerm();
  el['term-dot'].classList.add('live');
  renderTabs();
  updateCount();
}

/* One chunk of output. The bus has already coalesced these, so this is ~30
 * calls a second at worst. */
export function shellOutput(msg) {
  if (!msg || !msg.id) return;
  const entry = shellBox(msg.id);
  if (!entry.box.parentNode) {
    el['term-body'].appendChild(entry.box);
    renderTabs();
  }
  appendText(entry, msg.text || '');
  if (msg.id === current) scrollToEnd();
}

/* The command finished. The badge says how it went, and the dot stops. */
export function shellDone(msg) {
  if (!msg || !msg.id) return;
  const entry = shellBox(msg.id);
  paintHead(entry, {
    command: entry.cmd.textContent,
    running: false,
    exit: msg.exit,
    timeout: msg.timeout,
    denied: msg.denied,
    cancelled: msg.cancelled,
  });
  if (msg.id === current) {
    el['term-foot'].textContent = `${entry.cmd.textContent}  ·  `
      + entry.badge.textContent
      + (msg.seconds ? `  ·  ${msg.seconds}s` : '');
  }
  const anyRunning = Array.from(shells.values())
    .some((e) => e.box.classList.contains('running'));
  el['term-dot'].classList.toggle('live', anyRunning);
  renderTabs();
  updateCount();
}

function updateCount() {
  const total = shells.size;
  const running = Array.from(shells.values())
    .filter((e) => e.box.classList.contains('running')).length;
  el['term-count'].textContent = total
    ? (running ? `${running} running · ${total}` : `${total}`)
    : '';
}

/* ── the snapshot ───────────────────────────────────────────────────────── */

/* A tab that opens mid-scan paints the scan. The harness keeps each shell's
 * output so far, so this is a replay rather than a re-run — and it is the
 * difference between "the terminal is empty" and "here is what feroxbuster
 * has found in the last ninety seconds". */
export function renderShells(list) {
  if (!Array.isArray(list) || !list.length) return;
  for (const shell of list) {
    if (!shell || !shell.id) continue;
    const entry = shellBox(shell.id);
    if (!entry.box.parentNode) el['term-body'].appendChild(entry.box);
    paintHead(entry, shell);
    if (shell.stdout) appendText(entry, shell.stdout);
    if (shell.stderr) appendText(entry, shell.stderr);
  }
  const last = list[list.length - 1];
  if (last && last.id) showShell(last.id);
  const anyRunning = list.some((s) => s.running);
  el['term-dot'].classList.toggle('live', anyRunning);
  renderTabs();
  updateCount();
  if (anyRunning) openTerm();
}

/* A session switch is a different set of commands. The pane's copy has to go:
 * appending the new session's output to the old session's box would show one
 * engagement's scan under another's name. */
export function resetTerm() {
  shells.clear();
  current = '';
  if (el['term-body']) el['term-body'].innerHTML = '';
  if (el['term-foot']) el['term-foot'].textContent = '—';
  if (el['term-count']) el['term-count'].textContent = '';
  if (el['term-dot']) el['term-dot'].classList.remove('live');
  if (el.term) el.term.classList.remove('min');
}

/* The dot on the workbench button: something is running and the pane is
 * closed. Without it the operator has no way to know a scan is in flight. */
export function markUnseen() {
  if (isOpen()) return;
  const dot = el['term-dot'];
  if (dot) dot.classList.add('unseen');
}

export function markSeen() {
  const dot = el['term-dot'];
  if (dot) dot.classList.remove('unseen');
}

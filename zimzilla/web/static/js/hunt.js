/* hunt.js — the bug-hunt console: the target form, the web, the tracker, the store.
 *
 * `/bug-hunt` is the one command in ZimZilla that is not a turn. It runs its
 * own recon agent, its own planner and ten concurrent workers, and it streams
 * a whole vocabulary of `hunt_*` events that the web front-end had no arm for.
 * This module is the web's answer to the TUI's wave view: a target form, a
 * spider web of the ten agents with ZIM-TRACK at the hub, a tracker that
 * tallies what the campaign has confirmed, and the campaign store on disk —
 * every scope, every wave, every finding, readable.
 *
 * **The web is the wave.** Ten agents run at once against one target, and the
 * shape of that is a hub with ten spokes: ZIM-TRACK in the middle, one node per
 * agent on a ring, a thread from the hub to each node that lights when that
 * agent reports a tool call and flashes when it reports a finding. A finding
 * lands on the hub as a bead on the severity ring, so the tracker is not a
 * number in a corner — it is the thing the web is spun around.
 *
 * **The store is the report.** Everything the engine writes lands in
 * `<state_dir>/hunts/<scope>/`: recon notes, one `wave-<n>/` per wave with its
 * plan and its findings, and the occasional summary. The report panel reads
 * that back — a campaign list, then the campaign's waves with their rosters
 * and their findings, then one finding in full. Nothing here is a paraphrase:
 * it is the files the campaign wrote.
 *
 * **The stop button is the engine's own.** `hunt_stop` sets the same
 * `asyncio.Event` `/stop-hunt` sets, and `run_hunt` races it against the wave,
 * so the in-flight agents are cancelled rather than waited out.
 */

import { state } from './store.js';

const $ = (id) => document.getElementById(id);

/* ── the element map ────────────────────────────────────────────────────── */

const el = {};

export function cacheHuntElements() {
  const ids = [
    'hunt', 'hunt-close', 'hunt-min', 'hunt-target', 'hunt-go', 'hunt-stop',
    'hunt-fresh', 'hunt-loop', 'hunt-wave', 'hunt-status', 'hunt-dot',
    'hunt-web', 'hunt-web-svg', 'hunt-web-empty', 'hunt-web-meta',
    'hunt-web-toggle',
    'hunt-track', 'hunt-track-counts', 'hunt-track-feed',
    'hunt-tabs', 'hunt-tab-recon', 'hunt-tab-report', 'hunt-tab-findings',
    'hunt-pane-recon', 'hunt-pane-report', 'hunt-pane-findings',
    'hunt-recon', 'hunt-recon-meta',
    'hunt-campaigns', 'hunt-campaign', 'hunt-campaign-title',
    'hunt-campaign-body', 'hunt-campaign-back',
    'hunt-findings', 'hunt-findings-meta',
    'hunt-detail', 'hunt-detail-title', 'hunt-detail-body', 'hunt-detail-close',
    'btn-hunt',
  ];
  for (const id of ids) el[id] = $(id);
  return el;
}

export function getHuntEl(id) { return el[id]; }

/* ── the model ──────────────────────────────────────────────────────────── */

/* One campaign in flight, as the events describe it. Kept here rather than in
 * the store: it is a view of a stream, not a fact about the session, and
 * nothing outside this module reads it. */
const live = {
  target: '',
  directory: '',
  wave: 0,
  running: false,
  stopping: false,
  agents: [],          // {name, index, status, tool, findings, worst, flash}
  findings: [],        // every finding this campaign has confirmed
  recon: '',           // the recon report, as it streams
  reconTools: [],      // the recon agent's tool calls
  plan: '',            // the planner's reasoning, as it streams
  planTools: [],
  roster: [],          // the planner's briefs, once it has written them
  waves: [],           // one row per finished wave
  started: 0,
  ended: 0,
};

/* The campaign store, as the last `hunt` snapshot described it. */
let campaigns = [];
/* The campaign the report panel is showing, or null for the list. */
let openCampaign = null;
/* The finding the detail drawer is showing, or null. */
let openFinding = null;
/* Which tab the console is on. */
let activeTab = 'recon';
/* Which severity the findings tab is filtered to, or '' for all of them. */
let findingsFilter = '';

const SEVERITIES = ['critical', 'high', 'medium', 'low', 'info'];
const SEV_LABEL = {
  critical: 'CRIT', high: 'HIGH', medium: 'MED', low: 'LOW', info: 'INFO',
};
/* The colour each rung is drawn in. Read off the theme's own variables so a
 * theme switch carries the web with it — the same rule the TUI's wave view
 * follows. */
const SEV_VAR = {
  critical: '--red', high: '--red', medium: '--amber',
  low: '--primary', info: '--text-dim',
};

/* ── the drawer ─────────────────────────────────────────────────────────── */

export function isOpen() {
  return el.hunt && !el.hunt.hidden;
}

export function openHunt(tab) {
  if (!el.hunt) return;
  el.hunt.hidden = false;
  if (tab) showTab(tab);
  el['btn-hunt'].classList.add('active');
  document.documentElement.classList.add('hunt-open');
  // Opening the console is asking to see it: a minimised console that stays a
  // strip when the operator clicks the button again is a button that did
  // nothing.
  setMinimised(false);
  // The web is drawn at whatever size the console is, so it has to be redrawn
  // when the console opens — a canvas laid out while hidden has no width.
  requestAnimationFrame(() => drawWeb());
}

export function closeHunt() {
  if (!el.hunt) return;
  el.hunt.hidden = true;
  el['btn-hunt'].classList.remove('active');
  document.documentElement.classList.remove('hunt-open');
  document.documentElement.classList.remove('hunt-min');
}

export function toggleHunt(tab) {
  if (isOpen() && (!tab || tab === activeTab)) closeHunt();
  else openHunt(tab);
}

/* ── minimised: a strip on the right edge ───────────────────────────────── */

export function isMinimised() {
  return document.documentElement.classList.contains('hunt-min');
}

/* The console takes the whole screen, which is right while a wave is running
 * and wrong the moment the operator wants to read the transcript. Minimising
 * leaves a 34px strip — the dot still says whether a wave is live — and gives
 * the body its width back. */
export function setMinimised(min) {
  const on = !!min;
  document.documentElement.classList.toggle('hunt-min', on);
  if (el['hunt-min']) {
    el['hunt-min'].textContent = on ? '◂' : '▸';
    el['hunt-min'].title = on ? 'restore the console' : 'minimise to the side';
  }
  // The web is laid out at the console's width, so a strip has no web to draw
  // and a restored console has to be drawn again.
  if (!on) requestAnimationFrame(() => drawWeb());
}

export function toggleMinimised() {
  setMinimised(!isMinimised());
}

export function showTab(tab) {
  activeTab = ['recon', 'report', 'findings'].includes(tab) ? tab : 'recon';
  for (const name of ['recon', 'report', 'findings']) {
    const pane = el[`hunt-pane-${name}`];
    const btn = el[`hunt-tab-${name}`];
    if (pane) pane.hidden = name !== activeTab;
    if (btn) btn.classList.toggle('active', name === activeTab);
  }
  // The web is the wave's shape, so it is only worth its height while a wave
  // is running. Reading a report through a 200px window is not reading it, so
  // the report and findings tabs collapse the web to a strip — the operator
  // can open it again with the toggle, and a running wave opens it for them.
  if (activeTab !== 'recon' && !live.running) setWebCollapsed(true);
  if (activeTab === 'recon') drawWeb();
  // The findings tab is a filtered list, so it has to be painted when it is
  // opened rather than only when a lane is clicked — otherwise the tab is
  // empty until the operator happens to click a severity.
  if (activeTab === 'findings') renderFindings(findingsFilter);
  if (activeTab === 'report') renderCampaigns();
}

/* Collapse or expand the web. The toggle is the operator's; the tab switch
 * above is the console's own. */
export function setWebCollapsed(collapsed) {
  if (!el['hunt-web']) return;
  el['hunt-web'].classList.toggle('collapsed', !!collapsed);
  if (!collapsed) requestAnimationFrame(() => drawWeb());
}

export function toggleWeb() {
  if (!el['hunt-web']) return;
  setWebCollapsed(!el['hunt-web'].classList.contains('collapsed'));
}

/* ── the snapshot ───────────────────────────────────────────────────────── */

/* A cold tab paints from the snapshot: the campaign in flight (if any) and the
 * store. Called from `applyState` on every state frame, so a session switch
 * repaints the console for the session that is now on screen. */
export function renderHunt(snap) {
  if (!snap) return;
  campaigns = snap.campaigns || [];
  if (snap.live) {
    // A campaign is running in this session. Adopt it: the events that follow
    // will fill in the agents and the findings, but the target and the wave
    // are already known and the panel must not look idle.
    live.target = snap.live.target || live.target;
    live.directory = snap.live.directory || live.directory;
    live.wave = snap.live.wave || live.wave;
    live.running = true;
    live.stopping = !!snap.live.stopping;
    if (Array.isArray(snap.live.findings) && !live.findings.length) {
      live.findings = snap.live.findings.slice();
    }
  } else if (live.running) {
    // The snapshot says nothing is running and we thought something was: the
    // campaign ended while this tab was away. Stop pretending it is live.
    live.running = false;
  }
  renderStatus();
  renderTracker();
  renderRecon();
  renderCampaigns();
  drawWeb();
  // Nothing live and nothing open: open the newest campaign on disk, so the
  // report panel is a report rather than a list waiting to be clicked. The
  // operator asked to read what the campaigns found; making them click the
  // first row to see anything is a step that earns nothing.
  if (!live.running && !openCampaign && campaigns.length) {
    window.__zim.huntCampaign(campaigns[0].scope);
  }
}

/* ── the target form ────────────────────────────────────────────────────── */

export function startHunt() {
  const target = (el['hunt-target'].value || '').trim();
  if (!target) {
    setStatus('a target is required — a host, a domain or a URL', 'warn');
    el['hunt-target'].focus();
    return;
  }
  if (live.running) {
    setStatus('a campaign is already running — stop it first', 'warn');
    return;
  }
  resetLive(target);
  window.__zim.huntStart({
    target,
    fresh: !!el['hunt-fresh'].checked,
    loop: !!el['hunt-loop'].checked,
    wave: (el['hunt-wave'].value || '').trim() || null,
  });
  setStatus(`starting — ${target}`, 'live');
}

export function stopHunt() {
  if (!live.running) return;
  live.stopping = true;
  window.__zim.huntStop();
  setStatus('stopping — cancelling the wave…', 'warn');
  renderStatus();
}

function resetLive(target) {
  live.target = target;
  live.directory = '';
  live.wave = 0;
  live.running = true;
  live.stopping = false;
  live.agents = [];
  live.findings = [];
  live.recon = '';
  live.reconTools = [];
  live.plan = '';
  live.planTools = [];
  live.roster = [];
  live.waves = [];
  live.started = Date.now();
  live.ended = 0;
  openFinding = null;
  renderStatus();
  renderTracker();
  renderRecon();
  drawWeb();
}

function setStatus(text, kind) {
  if (!el['hunt-status']) return;
  el['hunt-status'].textContent = text;
  el['hunt-status'].className = 'hunt-status' + (kind ? ' ' + kind : '');
}

function renderStatus() {
  const dot = el['hunt-dot'];
  if (dot) {
    dot.classList.toggle('live', live.running && !live.stopping);
    dot.classList.toggle('stopping', live.running && live.stopping);
  }
  if (el['hunt-stop']) el['hunt-stop'].disabled = !live.running;
  if (el['hunt-go']) el['hunt-go'].disabled = live.running;
  if (!live.running) return;
  const bits = [];
  if (live.target) bits.push(live.target);
  if (live.wave) bits.push(`wave ${live.wave}`);
  if (live.agents.length) {
    const done = live.agents.filter((a) => a.status === 'done').length;
    bits.push(`${done}/${live.agents.length} agents`);
  }
  if (live.findings.length) bits.push(`${live.findings.length} finding(s)`);
  if (live.stopping) bits.push('stopping…');
  setStatus(bits.join('  ·  ') || 'running', live.stopping ? 'warn' : 'live');
}

/* ── the events ─────────────────────────────────────────────────────────── */

/* Every `hunt_*` event the engine emits, in one switch. The engine's own
 * vocabulary is the contract: this is the client half of it, and an event the
 * console does not know about is logged rather than swallowed. */
export function huntEvent(msg) {
  const type = msg.type;
  switch (type) {
    case 'hunt_begin':
      live.target = msg.target || live.target;
      live.directory = msg.directory || live.directory;
      live.wave = msg.wave || live.wave;
      live.running = true;
      live.stopping = false;
      live.started = Date.now();
      setStatus(`recon — ${live.target}`, 'live');
      renderStatus();
      drawWeb();
      break;

    case 'hunt_recon_start':
      live.target = msg.target || live.target;
      live.directory = msg.directory || live.directory;
      live.recon = '';
      live.reconTools = [];
      setStatus(`recon — mapping ${live.target}`, 'live');
      renderRecon();
      break;

    case 'hunt_recon_text':
      live.recon += msg.text || '';
      renderRecon();
      break;

    case 'hunt_recon_tool':
      live.reconTools.push({
        tool: msg.tool || '?',
        args: msg.args || {},
        blocked: !!msg.blocked,
      });
      renderRecon();
      break;

    case 'hunt_recon_done':
      live.recon = msg.text || live.recon;
      renderRecon();
      setStatus('recon done — planning the wave', 'live');
      break;

    case 'hunt_recon_skipped':
      // The scope was already mapped. The carried findings are the ones an
      // earlier campaign confirmed, and they belong in the tracker now.
      live.recon = live.recon || '';
      for (const f of msg.findings || []) addFinding(f, true);
      setStatus(
        `recon reused (${msg.age_days || 0}d old) — planning from `
        + `${(msg.findings || []).length} earlier finding(s)`, 'live');
      renderRecon();
      renderTracker();
      break;

    case 'hunt_refused':
      live.running = false;
      setStatus(msg.message || 'refused', 'warn');
      renderStatus();
      break;

    case 'hunt_wave_start':
      live.wave = msg.wave || live.wave;
      live.plan = '';
      live.planTools = [];
      live.roster = [];
      live.agents = [];
      // A wave is starting: the web is the thing to look at, so it opens even
      // if the operator had collapsed it to read the last report.
      setWebCollapsed(false);
      setStatus(`wave ${live.wave} — planning`, 'live');
      renderStatus();
      drawWeb();
      break;

    case 'hunt_plan_text':
      live.plan += msg.text || '';
      renderRecon();
      break;

    case 'hunt_plan_tool':
      live.planTools.push({
        tool: msg.tool || '?', args: msg.args || {}, blocked: !!msg.blocked,
      });
      renderRecon();
      break;

    case 'hunt_plan':
      live.roster = msg.workers || [];
      live.agents = live.roster.map((w, i) => ({
        name: w.name || `agent-${i + 1}`,
        index: i,
        brief: w.brief || '',
        owns: w.owns || [],
        status: 'queued',
        tool: '',
        findings: 0,
        worst: '',
        flash: 0,
      }));
      setStatus(
        `wave ${live.wave} — ${live.agents.length} agents launched`
        + (msg.fell_back ? ' (fixed vector fallback)' : ''), 'live');
      renderStatus();
      drawWeb();
      break;

    case 'hunt_agent_start': {
      const cell = agentCell(msg.name);
      if (cell) {
        cell.status = 'running';
        cell.brief = msg.brief || cell.brief;
      }
      renderStatus();
      drawWeb();
      break;
    }

    case 'hunt_agent_tool': {
      const cell = agentCell(msg.name);
      if (cell) {
        cell.status = 'running';
        cell.tool = summarise(msg.tool, msg.args);
        cell.toolAt = Date.now();
      }
      drawWeb();
      break;
    }

    case 'hunt_agent_result': {
      const cell = agentCell(msg.name);
      if (cell) cell.tool = summarise(msg.tool, msg.args);
      drawWeb();
      break;
    }

    case 'hunt_agent_text':
      // The agent's own reasoning. The web has no room for prose; the
      // transcript carries it, and the console keeps the shape of the wave.
      break;

    case 'hunt_agent_done': {
      const cell = agentCell(msg.name);
      if (cell) {
        cell.status = msg.ok ? 'done' : 'failed';
        cell.tool = msg.ok ? '' : (msg.error || 'failed');
      }
      renderStatus();
      drawWeb();
      break;
    }

    case 'hunt_finding':
      addFinding(msg.finding || {}, false);
      renderTracker();
      drawWeb();
      break;

    case 'hunt_wave_end':
      live.waves.push({
        wave: msg.wave, agents: msg.agents, ok: msg.ok, found: msg.found,
        cost: msg.cost, fell_back: msg.fell_back,
      });
      setStatus(
        `wave ${msg.wave} done — ${msg.ok}/${msg.agents} ok, `
        + `${msg.found} finding(s)`, 'live');
      renderStatus();
      drawWeb();
      break;

    case 'hunt_summary_done':
      setStatus(`report archived — ${msg.path || ''}`, 'live');
      break;

    case 'hunt_end':
      live.running = false;
      live.ended = Date.now();
      setStatus(
        `hunt ended — ${msg.wave} wave(s), ${msg.findings} finding(s), `
        + `${msg.saved} report(s)`, 'ok');
      renderStatus();
      drawWeb();
      // The store changed: ask for it again so the report panel shows the
      // campaign that just finished rather than the one before it.
      window.__zim.huntRefresh();
      break;

    case 'hunt_stopping':
      live.stopping = true;
      setStatus('stopping — cancelling the wave…', 'warn');
      renderStatus();
      break;

    case 'hunt_closed':
      live.running = false;
      live.stopping = false;
      live.ended = Date.now();
      if (!live.findings.length && msg.findings) {
        setStatus(`hunt closed — ${msg.findings} finding(s)`, 'ok');
      }
      renderStatus();
      drawWeb();
      window.__zim.huntRefresh();
      break;

    default:
      console.debug('unhandled hunt event', type, msg);
  }
}

function agentCell(name) {
  return live.agents.find((a) => a.name === name) || null;
}

function addFinding(f, carried) {
  if (!f || !f.title) return;
  const key = `${(f.title || '').toLowerCase()}|${(f.asset || '').toLowerCase()}`;
  if (live.findings.some((x) =>
    `${(x.title || '').toLowerCase()}|${(x.asset || '').toLowerCase()}` === key)) {
    return;
  }
  const row = { ...f, carried: !!carried || !!f.carried };
  live.findings.push(row);
  const cell = agentCell(f.agent);
  if (cell) {
    cell.findings += 1;
    cell.flash = Date.now();
    const sev = String(f.severity || 'info').toLowerCase();
    if (!cell.worst || SEVERITIES.indexOf(sev) < SEVERITIES.indexOf(cell.worst)) {
      cell.worst = sev;
    }
  }
}

function summarise(tool, args) {
  if (!tool) return '';
  if (tool === 'bash') return '$ ' + String(args.command || '').slice(0, 60);
  if (tool === 'report_finding') return '◆ ' + String(args.title || '').slice(0, 50);
  if (tool === 'read_file' || tool === 'write_file' || tool === 'edit_file') {
    return String(args.path || '');
  }
  if (tool === 'grep') return `/${args.pattern || ''}/`;
  if (tool === 'glob') return String(args.pattern || '');
  if (tool === 'web_fetch' || tool === 'browse') return String(args.url || '');
  if (tool === 'search_web') return String(args.query || '');
  return tool;
}

/* ── the tracker ────────────────────────────────────────────────────────── */

function renderTracker() {
  const box = el['hunt-track-counts'];
  if (!box) return;
  // Mid-campaign the tracker is the live tally. With nothing running it is the
  // campaign the report panel has open — the tracker is the same view of the
  // same findings, and an empty rail beside a campaign with 31 findings reads
  // as "this campaign found nothing".
  const source = live.findings.length
    ? live.findings
    : (openCampaign ? openCampaign.findings : []);
  const counts = { critical: 0, high: 0, medium: 0, low: 0, info: 0 };
  for (const f of source) {
    const sev = String(f.severity || 'info').toLowerCase();
    counts[sev in counts ? sev : 'info'] += 1;
  }
  box.innerHTML = '';
  for (const sev of SEVERITIES) {
    const row = document.createElement('button');
    row.className = 'hunt-lane' + (counts[sev] ? ' has' : '');
    row.type = 'button';
    row.title = `${counts[sev]} ${sev} finding(s) — click to read them`;
    row.innerHTML = `<span class="hunt-lane-label">${SEV_LABEL[sev]}</span>`
      + `<span class="hunt-lane-bar"><i style="width:${Math.min(100, counts[sev] * 12)}%"></i></span>`
      + `<span class="hunt-lane-count">${counts[sev]}</span>`;
    row.onclick = () => {
      findingsFilter = sev;
      showTab('findings');
      renderFindings(sev);
    };
    box.appendChild(row);
  }
  const feed = el['hunt-track-feed'];
  if (feed) {
    feed.innerHTML = '';
    const recent = source.slice(-4).reverse();
    if (!recent.length) {
      feed.innerHTML = '<li class="empty">no findings yet</li>';
    }
    for (const f of recent) {
      const li = document.createElement('li');
      li.className = 'hunt-feed-row ' + String(f.severity || 'info').toLowerCase();
      li.textContent = `[${SEV_LABEL[String(f.severity || 'info').toLowerCase()] || 'INFO'}] ${f.title || ''}`;
      li.title = f.title || '';
      li.onclick = () => openFindingDetail(f);
      feed.appendChild(li);
    }
  }
}

/* ── the web ────────────────────────────────────────────────────────────── */

/* The spider web: ZIM-TRACK at the hub, one node per agent on a ring, a thread
 * from the hub to each node. The thread is the agent's life — dim while it is
 * queued, lit while it is running, bright when it reports a finding, and dead
 * when it fails. A finding lands on the hub as a bead on the severity ring, so
 * the tracker is the thing the web is spun around rather than a number in a
 * corner.
 *
 * Drawn as SVG rather than canvas: the nodes are clickable, the labels are
 * selectable text, and a theme switch recolours the whole thing through the
 * CSS custom properties with no redraw. */
function drawWeb() {
  const svg = el['hunt-web-svg'];
  const empty = el['hunt-web-empty'];
  if (!svg) return;
  const box = el['hunt-web'];
  const w = box ? box.clientWidth : 0;
  const h = box ? box.clientHeight : 0;
  if (!w || !h) return;

  const agents = live.agents;
  if (!agents.length) {
    svg.innerHTML = '';
    if (empty) {
      empty.hidden = false;
      empty.textContent = live.running
        ? (live.wave ? `wave ${live.wave} — the planner is writing the briefs…`
          : 'recon is mapping the target…')
        : 'no wave running — enter a target and press HACK';
    }
    return;
  }
  if (empty) empty.hidden = true;

  const cx = w / 2;
  const cy = h / 2;
  const radius = Math.max(60, Math.min(w, h) / 2 - 46);
  const hubR = Math.max(30, Math.min(46, radius * 0.34));
  const nodeR = 15;

  const parts = [];
  parts.push(`<svg viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" `
    + `xmlns="http://www.w3.org/2000/svg" class="hunt-web-svg-inner">`);

  // The severity ring: one arc per rung, drawn as a circle whose dash length
  // is the share of findings on that rung. It is the tracker, drawn.
  const counts = { critical: 0, high: 0, medium: 0, low: 0, info: 0 };
  for (const f of live.findings) {
    const sev = String(f.severity || 'info').toLowerCase();
    counts[sev in counts ? sev : 'info'] += 1;
  }
  const total = live.findings.length;
  const ringR = hubR + 9;
  const circ = 2 * Math.PI * ringR;
  parts.push(`<circle class="hunt-ring-track" cx="${cx}" cy="${cy}" r="${ringR}"/>`);
  if (total) {
    let offset = 0;
    for (const sev of SEVERITIES) {
      if (!counts[sev]) continue;
      const share = counts[sev] / total;
      const len = circ * share;
      parts.push(
        `<circle class="hunt-ring-seg sev-${sev}" cx="${cx}" cy="${cy}" `
        + `r="${ringR}" stroke-dasharray="${len - 2} ${circ - len + 2}" `
        + `stroke-dashoffset="${-offset}" `
        + `transform="rotate(-90 ${cx} ${cy})"/>`);
      offset += len;
    }
  }

  // The threads. One per agent, from the hub to the node.
  agents.forEach((a, i) => {
    const angle = (i / agents.length) * Math.PI * 2 - Math.PI / 2;
    const nx = cx + Math.cos(angle) * radius;
    const ny = cy + Math.sin(angle) * radius;
    a._x = nx;
    a._y = ny;
    const cls = ['hunt-thread'];
    if (a.status === 'running') cls.push('running');
    if (a.status === 'done') cls.push('done');
    if (a.status === 'failed') cls.push('failed');
    if (a.findings) cls.push('found');
    if (a.flash && Date.now() - a.flash < 2500) cls.push('flash');
    parts.push(
      `<line class="${cls.join(' ')}" x1="${cx}" y1="${cy}" `
      + `x2="${nx}" y2="${ny}" data-agent="${esc(a.name)}"/>`);
  });

  // The hub: ZIM-TRACK.
  parts.push(`<circle class="hunt-hub" cx="${cx}" cy="${cy}" r="${hubR}"/>`);
  parts.push(`<circle class="hunt-hub-pulse" cx="${cx}" cy="${cy}" r="${hubR}"/>`);
  parts.push(
    `<text class="hunt-hub-label" x="${cx}" y="${cy - 4}" `
    + `text-anchor="middle">ZIM-TRACK</text>`);
  parts.push(
    `<text class="hunt-hub-count" x="${cx}" y="${cy + 14}" `
    + `text-anchor="middle">${total}</text>`);

  // The nodes.
  agents.forEach((a, i) => {
    const nx = a._x;
    const ny = a._y;
    const cls = ['hunt-node'];
    if (a.status === 'running') cls.push('running');
    if (a.status === 'done') cls.push('done');
    if (a.status === 'failed') cls.push('failed');
    if (a.findings) cls.push('found');
    if (a.flash && Date.now() - a.flash < 2500) cls.push('flash');
    if (a.worst) cls.push('sev-' + a.worst);
    parts.push(
      `<g class="${cls.join(' ')}" data-agent="${esc(a.name)}" `
      + `data-index="${i}">`
      + `<circle class="hunt-node-dot" cx="${nx}" cy="${ny}" r="${nodeR}"/>`
      + `<text class="hunt-node-glyph" x="${nx}" y="${ny + 4}" `
      + `text-anchor="middle">${a.findings ? a.findings : (a.status === 'done' ? '✓' : (a.status === 'failed' ? '✕' : '·'))}</text>`
      + `<text class="hunt-node-name" x="${nx}" y="${ny + nodeR + 13}" `
      + `text-anchor="middle">${esc(shortName(a.name))}</text>`
      + `</g>`);
  });

  parts.push('</svg>');
  svg.innerHTML = parts.join('');

  // The nodes are clickable: a click opens that agent's brief and what it is
  // running. The web is the wave's shape, and the shape has to be readable.
  for (const node of svg.querySelectorAll('.hunt-node')) {
    node.addEventListener('click', () => {
      const cell = agentCell(node.dataset.agent);
      if (cell) showAgent(cell);
    });
  }

  const meta = el['hunt-web-meta'];
  if (meta) {
    const running = agents.filter((a) => a.status === 'running').length;
    const done = agents.filter((a) => a.status === 'done').length;
    meta.textContent = live.running
      ? `${running} running · ${done} done · ${total} finding(s)`
      : `${agents.length} agents · ${total} finding(s)`;
  }
}

function shortName(name) {
  const s = String(name || '');
  return s.length > 14 ? s.slice(0, 13) + '…' : s;
}

/* A click on a node: what that agent was told to do and what it is running. */
function showAgent(cell) {
  const lines = [
    `AGENT  ${cell.name}`,
    `status ${cell.status}${cell.findings ? ` · ${cell.findings} finding(s)` : ''}`,
    '',
  ];
  if (cell.owns && cell.owns.length) {
    lines.push('OWNS', '  ' + cell.owns.join(', '), '');
  }
  if (cell.brief) lines.push('BRIEF', cell.brief, '');
  if (cell.tool) lines.push('NOW', '  ' + cell.tool);
  openDetail(`agent — ${cell.name}`, lines.join('\n'));
}

/* ── the recon tab ──────────────────────────────────────────────────────── */

function renderRecon() {
  const box = el['hunt-recon'];
  if (!box) return;
  const bits = [];
  // Mid-campaign the recon is the live stream. With nothing running it is the
  // recon the open campaign wrote to disk — the same notes, read back, so the
  // tab is not empty for a campaign that has already mapped its target.
  const archived = !live.recon && openCampaign ? openCampaign.recon : '';
  if (live.recon) {
    bits.push('RECON', live.recon.trim(), '');
  } else if (archived) {
    bits.push('RECON — from disk', archived.trim(), '');
  }
  if (live.reconTools.length) {
    bits.push('RECON TOOLS');
    for (const t of live.reconTools.slice(-30)) {
      bits.push(`  ${t.blocked ? '⛔' : '▸'} ${summarise(t.tool, t.args)}`);
    }
    bits.push('');
  }
  if (live.plan) {
    bits.push(`WAVE ${live.wave} — PLANNER`, live.plan.trim(), '');
  }
  if (live.planTools.length) {
    bits.push('PLANNER TOOLS');
    for (const t of live.planTools.slice(-20)) {
      bits.push(`  ${t.blocked ? '⛔' : '▸'} ${summarise(t.tool, t.args)}`);
    }
    bits.push('');
  }
  if (live.roster.length) {
    bits.push(`WAVE ${live.wave} — ${live.roster.length} AGENTS`);
    for (const w of live.roster) {
      bits.push(`  ▸ ${w.name}`, `    ${(w.brief || '').slice(0, 200)}`);
    }
  }
  if (!bits.length) {
    box.innerHTML = '<div class="hunt-empty">no recon yet — enter a target and press HACK</div>';
  } else {
    box.textContent = bits.join('\n');
  }
  const meta = el['hunt-recon-meta'];
  if (meta) {
    const target = live.target || (openCampaign ? openCampaign.target : '');
    const dir = live.directory || (openCampaign ? openCampaign.directory : '');
    meta.textContent = target
      ? `${target}${dir ? '  ·  ' + dir : ''}`
      : '—';
  }
  box.scrollTop = box.scrollHeight;
}

/* ── the report tab: the campaign store ─────────────────────────────────── */

function renderCampaigns() {
  const list = el['hunt-campaigns'];
  if (!list) return;
  list.innerHTML = '';
  if (!campaigns.length) {
    list.innerHTML = '<li class="hunt-empty">no campaigns on disk yet</li>';
    return;
  }
  for (const c of campaigns) {
    const li = document.createElement('li');
    li.className = 'hunt-camp' + (openCampaign && openCampaign.scope === c.scope ? ' active' : '');
    const counts = c.counts || {};
    const sevBits = SEVERITIES
      .filter((s) => counts[s])
      .map((s) => `<span class="hunt-sev sev-${s}">${counts[s]} ${SEV_LABEL[s]}</span>`)
      .join('');
    li.innerHTML = `
      <div class="hunt-camp-head">
        <span class="hunt-camp-target">${esc(c.target || c.scope)}</span>
        <span class="hunt-camp-waves">${c.waves} wave${c.waves === 1 ? '' : 's'}</span>
      </div>
      <div class="hunt-camp-meta">
        <span class="hunt-camp-findings">${c.findings} finding${c.findings === 1 ? '' : 's'}</span>
        ${sevBits}
      </div>`;
    li.onclick = () => window.__zim.huntCampaign(c.scope);
    list.appendChild(li);
  }
}

/* One campaign, opened: its waves, each with what it aimed at and what it
 * found. This is the report the operator reads — the same files the campaign
 * wrote, in the order they were written. */
export function renderCampaign(camp) {
  if (!camp) return;
  openCampaign = camp;
  renderCampaigns();
  // The tracker and the recon tab read the open campaign when nothing is live,
  // so opening one repaints both — the rail is the same findings, and the
  // recon tab is the same notes.
  renderTracker();
  renderRecon();
  if (activeTab === 'findings') renderFindings();
  const title = el['hunt-campaign-title'];
  if (title) {
    title.textContent = `${camp.target || camp.scope} — ${camp.waves.length} wave(s), `
      + `${camp.findings.length} finding(s)`;
  }
  const body = el['hunt-campaign-body'];
  if (!body) return;
  body.innerHTML = '';

  if (camp.recon) {
    const recon = document.createElement('details');
    recon.className = 'hunt-camp-recon';
    recon.open = false;
    recon.innerHTML = `<summary>RECON — ${esc(camp.target || camp.scope)}</summary>`
      + `<pre>${esc(camp.recon)}</pre>`;
    body.appendChild(recon);
  }

  if (camp.summary) {
    const sum = document.createElement('details');
    sum.className = 'hunt-camp-summary';
    sum.innerHTML = `<summary>SUMMARY — ${esc(camp.summary_path || '')}</summary>`
      + `<pre>${esc(camp.summary)}</pre>`;
    body.appendChild(sum);
  }

  for (const wave of camp.waves) {
    const section = document.createElement('section');
    section.className = 'hunt-wave';
    const head = document.createElement('div');
    head.className = 'hunt-wave-head';
    head.innerHTML = `<span class="hunt-wave-num">WAVE ${wave.number}</span>`
      + `<span class="hunt-wave-agents">${wave.agents || wave.roster.length} agents</span>`
      + (wave.fell_back ? '<span class="hunt-wave-fallback">fixed vector fallback</span>' : '')
      + `<span class="hunt-wave-found">${wave.findings.length} finding(s)</span>`;
    section.appendChild(head);

    if (wave.summary) {
      const p = document.createElement('p');
      p.className = 'hunt-wave-summary';
      p.textContent = wave.summary;
      section.appendChild(p);
    }
    if (wave.roster.length) {
      const roster = document.createElement('div');
      roster.className = 'hunt-wave-roster';
      roster.textContent = wave.roster.join(' · ');
      section.appendChild(roster);
    }
    if (wave.findings.length) {
      const ul = document.createElement('ul');
      ul.className = 'hunt-wave-findings';
      for (const f of wave.findings) {
        const li = document.createElement('li');
        const sev = String(f.severity || 'info').toLowerCase();
        li.className = 'hunt-finding-row sev-' + sev;
        li.innerHTML = `<span class="hunt-sev sev-${sev}">${SEV_LABEL[sev] || 'INFO'}</span>`
          + `<span class="hunt-finding-title">${esc(f.title || '')}</span>`
          + `<span class="hunt-finding-agent">${esc(f.agent || '')}</span>`;
        li.onclick = () => openFindingDetail(f);
        ul.appendChild(li);
      }
      section.appendChild(ul);
    }
    body.appendChild(section);
  }
  if (!camp.waves.length) {
    body.innerHTML = '<div class="hunt-empty">this campaign has no waves on disk</div>';
  }
}

/* ── the findings tab ───────────────────────────────────────────────────── */

/* The tracker, as a list. Mid-campaign it reads the live findings; with no
 * campaign running it reads the campaign the report panel has open, or the
 * newest one on disk. */
export function renderFindings(severity) {
  const box = el['hunt-findings'];
  if (!box) return;
  if (severity !== undefined) findingsFilter = severity || '';
  const filter = findingsFilter;
  const source = live.findings.length
    ? live.findings
    : (openCampaign ? openCampaign.findings : []);
  const rows = source
    .filter((f) => !filter || String(f.severity || 'info').toLowerCase() === filter)
    .slice()
    .sort((a, b) => {
      const sa = SEVERITIES.indexOf(String(a.severity || 'info').toLowerCase());
      const sb = SEVERITIES.indexOf(String(b.severity || 'info').toLowerCase());
      return sa - sb || (a.wave || 0) - (b.wave || 0);
    });
  box.innerHTML = '';
  if (!rows.length) {
    box.innerHTML = '<li class="hunt-empty">no findings'
      + (filter ? ` on the ${filter} rung` : '') + '</li>';
  }
  for (const f of rows) {
    const sev = String(f.severity || 'info').toLowerCase();
    const li = document.createElement('li');
    li.className = 'hunt-finding-row sev-' + sev;
    li.innerHTML = `<span class="hunt-sev sev-${sev}">${SEV_LABEL[sev] || 'INFO'}</span>`
      + `<span class="hunt-finding-title">${esc(f.title || '')}</span>`
      + `<span class="hunt-finding-agent">w${f.wave || 0} · ${esc(f.agent || '')}</span>`;
    li.onclick = () => openFindingDetail(f);
    box.appendChild(li);
  }
  const meta = el['hunt-findings-meta'];
  if (meta) {
    meta.textContent = `${rows.length} finding(s)`
      + (filter ? ` on ${filter}` : '')
      + (live.findings.length ? ' · live' : (openCampaign ? ` · ${openCampaign.scope}` : ''));
  }
}

/* ── the detail drawer ──────────────────────────────────────────────────── */

/* One finding in full: what it is, where, what proves it, and how to fix it.
 * This is the thing the operator clicked on — a severity lane, a finding row,
 * or a bead on the web — and it is the campaign's own report, not a summary. */
export function openFindingDetail(f) {
  if (!f) return;
  openFinding = f;
  const sev = String(f.severity || 'info').toLowerCase();
  const lines = [
    `[${SEV_LABEL[sev] || 'INFO'}] ${f.title || ''}`,
    '',
    `asset      ${f.asset || '(not stated)'}`,
    `found by   ${f.agent || '?'} (wave ${f.wave || 0})`,
    f.carried ? 'carried    from an earlier campaign' : '',
    '',
  ];
  if (f.summary) lines.push('SUMMARY', f.summary, '');
  if (f.evidence) lines.push('EVIDENCE', f.evidence, '');
  if (f.remediation) lines.push('REMEDIATION', f.remediation, '');
  openDetail(`finding — ${f.title || ''}`, lines.filter((l) => l !== '').join('\n'));
}

function openDetail(title, text) {
  if (!el['hunt-detail']) return;
  el['hunt-detail-title'].textContent = title || '';
  el['hunt-detail-body'].textContent = text || '';
  el['hunt-detail'].hidden = false;
}

export function closeDetail() {
  if (el['hunt-detail']) el['hunt-detail'].hidden = true;
  openFinding = null;
}

export function isDetailOpen() {
  return !!(el['hunt-detail'] && !el['hunt-detail'].hidden);
}

/* ── the engine's answers to the console's own ops ──────────────────────── */

/* The campaign was accepted. The `hunt_begin` event that follows paints the
 * rest; this is the acknowledgement, and it is what tells the operator which
 * wave the engine is about to run — `next_wave_number` is the engine's answer,
 * not the console's guess. */
export function huntStarted(res) {
  if (!res || !res.ok) return;
  live.target = res.target || live.target;
  live.directory = res.directory || live.directory;
  if (res.wave) live.wave = res.wave;
  live.running = true;
  live.stopping = false;
  setStatus(`starting — ${live.target}`, 'live');
  renderStatus();
  drawWeb();
}

/* The stop was accepted. The wave unwinds on the engine's own stop event; the
 * console says so rather than looking like a button that did nothing. */
export function huntStopping(res) {
  if (!res || !res.ok) return;
  live.stopping = true;
  setStatus('stopping — cancelling the wave…', 'warn');
  renderStatus();
}

/* `/summary-hunt` mid-campaign: the flag is set and the report is written at
 * the next wave boundary, where nothing else is streaming. */
export function huntSummaryQueued(res) {
  if (!res || !res.ok) return;
  setStatus(`summary queued — written after wave ${res.wave || live.wave}`, 'live');
}

/* `/summary-hunt` with no campaign live: the report was written straight from
 * the archived findings. The store changed, so ask for it again. */
export function huntSummaryReady(res) {
  if (!res || !res.ok) return;
  setStatus(`report archived — ${res.directory || ''}`, 'ok');
  window.__zim.huntRefresh();
}

/* ── the campaign list, from the engine ─────────────────────────────────── */

export function setCampaigns(list) {
  campaigns = list || [];
  renderCampaigns();
}

/* ── switching sessions ─────────────────────────────────────────────────── */

/* A session switch is a different campaign. The live view is per-session, so
 * the console's copy of it has to go: leaving one session's wave on screen
 * under another session's name is the same bug the pane journals had. */
export function resetHunt() {
  live.target = '';
  live.directory = '';
  live.wave = 0;
  live.running = false;
  live.stopping = false;
  live.agents = [];
  live.findings = [];
  live.recon = '';
  live.reconTools = [];
  live.plan = '';
  live.planTools = [];
  live.roster = [];
  live.waves = [];
  openCampaign = null;
  openFinding = null;
  closeDetail();
  renderStatus();
  renderTracker();
  renderRecon();
  renderCampaigns();
  drawWeb();
}

/* ── the dot on the button ──────────────────────────────────────────────── */

export function markSeen() {
  if (el['hunt-dot']) el['hunt-dot'].classList.remove('unseen');
}

export function markUnseen() {
  if (isOpen()) return;
  if (el['hunt-dot']) el['hunt-dot'].classList.add('unseen');
}

/* ── a redraw on resize ─────────────────────────────────────────────────── */

/* The web is laid out in pixels, so a drawer that changes width has to be
 * redrawn or the ring is drawn for a box that no longer exists. */
export function bindHuntResize() {
  let pending = false;
  window.addEventListener('resize', () => {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => {
      pending = false;
      if (isOpen()) drawWeb();
    });
  });
}

/* The flash on a node is a two-and-a-half second animation, so the web has to
 * be redrawn once after it starts or the class never comes off. */
setInterval(() => {
  if (!isOpen()) return;
  if (live.agents.some((a) => a.flash && Date.now() - a.flash < 2600)) drawWeb();
}, 1200);

function esc(text) {
  return String(text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

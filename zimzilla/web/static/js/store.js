/* store.js — the client's state, and the only place it changes.
 *
 * A tiny observable store. The render layer subscribes and repaints what
 * changed; nothing else mutates state directly. That is what keeps a stream of
 * 30 delta frames a second from turning into 30 full re-renders — the store
 * coalesces, and the renderer diffs.
 */

const listeners = new Set();

export const state = {
  connected: false,
  sessions: [],
  active: 1,
  palette: null,
  theme: 'green',
  themes: [],
  themeSuggestions: [],
  // The colour the `system` swatch should be painted, so the theme panel can
  // show what `system` would actually look like rather than a guess. It is the
  // desktop palette's foreground, which is what `system` uses as its primary.
  systemSwatch: '',
  modes: {},
  mode: 'auto',
  model: '',
  modelId: '',
  effort: null,
  effortLevels: [],
  workdir: '',
  endpoint: '',
  source: '',
  sourceLabel: '',
  sources: [],
  contextWindow: 0,
  compactThreshold: 0,
  showThinking: true,
  unsafe: false,
  scopeArmed: false,
  todos: [],
  version: '',
  // The pentest browser's viewport, so a click on the picture can be mapped
  // back to a page pixel. It is a fact about the browser the engine launched,
  // not about this tab, which is why it arrives in the snapshot.
  pentestViewport: { width: 1280, height: 800 },
  // per-session transcript, keyed by uid
  transcripts: new Map(),
  // live turn state
  busy: false,
  streaming: false,
  activity: [],
  usage: { input: 0, output: 0, cost: 0, turns: 0, context: 0 },
  rain: true,
};

export function subscribe(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function emit(reason = '') {
  for (const fn of listeners) {
    try {
      fn(state, reason);
    } catch (e) {
      console.error('store listener failed', e);
    }
  }
}

export function set(patch, reason = '') {
  Object.assign(state, patch);
  emit(reason);
}

/* ── transcripts ────────────────────────────────────────────────────────── */

export function transcript(uid) {
  if (!state.transcripts.has(uid)) state.transcripts.set(uid, []);
  return state.transcripts.get(uid);
}

export function pushMessage(uid, msg) {
  const list = transcript(uid);
  list.push(msg);
  return msg;
}

export function clearTranscript(uid) {
  state.transcripts.set(uid, []);
}

/* ── activity feed ──────────────────────────────────────────────────────── */

export function noteActivity(text, kind = '') {
  const now = new Date();
  const stamp = now.toTimeString().slice(0, 8);
  state.activity.unshift({ text, kind, time: stamp });
  if (state.activity.length > 60) state.activity.length = 60;
  emit('activity');
}

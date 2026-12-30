/* anim.js — every animation in the interface, in one place.
 *
 * All of it is anime.js v5 (vendored, no CDN). The rules that keep it smooth:
 *
 *   * only `transform` and `opacity` are animated — the two properties the
 *     compositor can move without a layout pass;
 *   * a `createScope()` per surface, so switching a tab or closing a panel
 *     tears down that surface's animations instead of leaving them running;
 *   * `engine.pause()` when the tab is hidden — a background tab animating a
 *     matrix rain is a battery drain and a frame budget stolen from the tab
 *     the operator is actually looking at.
 */

import {
  animate, createTimeline, createScope, stagger, utils, engine,
} from '/static/vendor/anime.esm.min.js';

export { animate, createTimeline, createScope, stagger, utils, engine };

const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

/* ── the boot sequence ──────────────────────────────────────────────────── */

export function playBoot(onDone) {
  const boot = document.getElementById('boot');
  const letters = [...document.querySelectorAll('#boot-mark span')];
  const bar = document.getElementById('boot-bar-fill');
  const log = document.getElementById('boot-log');
  const sub = document.getElementById('boot-sub');

  if (reduced) {
    boot.classList.add('done');
    setTimeout(() => { boot.style.display = 'none'; onDone && onDone(); }, 60);
    return;
  }

  const lines = [
    ['loading engine', 'ok'],
    ['mounting tools', 'ok'],
    ['arming scope guard', 'ok'],
    ['connecting route', 'ok'],
    ['ZIMZILLA ONLINE', 'ok'],
  ];

  const tl = createTimeline({
    defaults: { ease: 'outExpo' },
    onComplete: () => {
      boot.classList.add('done');
      setTimeout(() => {
        boot.style.display = 'none';
        onDone && onDone();
      }, 700);
    },
  });

  tl.add(letters, {
    opacity: [0, 1],
    translateY: [18, 0],
    scale: [0.8, 1],
    duration: 620,
    delay: stagger(46),
  }, 0);

  tl.add(bar, {
    scaleX: [0, 1],
    duration: 1500,
    ease: 'inOutQuad',
  }, 260);

  lines.forEach(([text, cls], i) => {
    tl.add({
      duration: 1,
      onBegin: () => {
        const row = document.createElement('div');
        row.className = cls;
        row.textContent = `▸ ${text}`;
        log.appendChild(row);
        if (log.children.length > 4) log.removeChild(log.firstChild);
      },
    }, 300 + i * 300);
  });

  tl.add(sub, {
    opacity: [0.4, 1],
    duration: 400,
    ease: 'inOutSine',
  }, 300);

  return tl;
}

/* ── the matrix rain ────────────────────────────────────────────────────── */

export function startRain(canvas) {
  const ctx = canvas.getContext('2d', { alpha: true });
  let cols = 0;
  let drops = [];
  let raf = null;
  let running = false;
  let last = 0;
  const FPS = 24; // the rain is a texture, not a game — 24 is plenty
  const GLYPHS = 'アイウエオカキクケコサシスセソタチツテトナニヌネノ0123456789ABCDEF';

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.floor(window.innerWidth * dpr);
    canvas.height = Math.floor(window.innerHeight * dpr);
    canvas.style.width = window.innerWidth + 'px';
    canvas.style.height = window.innerHeight + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const size = 14;
    cols = Math.ceil(window.innerWidth / size);
    drops = new Array(cols).fill(0).map(() => Math.random() * -60);
    ctx.font = `${size}px ui-monospace, monospace`;
  }

  function frame(now) {
    if (!running) return;
    raf = requestAnimationFrame(frame);
    if (now - last < 1000 / FPS) return;
    last = now;

    const style = getComputedStyle(document.documentElement);
    const primary = style.getPropertyValue('--primary').trim() || '#00ff41';
    const bg = style.getPropertyValue('--bg').trim() || '#000';

    ctx.fillStyle = bg;
    ctx.globalAlpha = 0.12;
    ctx.fillRect(0, 0, window.innerWidth, window.innerHeight);
    ctx.globalAlpha = 1;
    ctx.fillStyle = primary;

    const size = 14;
    for (let i = 0; i < cols; i++) {
      const ch = GLYPHS[Math.floor(Math.random() * GLYPHS.length)];
      const x = i * size;
      const y = drops[i] * size;
      ctx.fillText(ch, x, y);
      if (y > window.innerHeight && Math.random() > 0.975) drops[i] = 0;
      drops[i] += 1;
    }
  }

  function start() {
    if (running) return;
    running = true;
    resize();
    raf = requestAnimationFrame(frame);
  }

  function stop() {
    running = false;
    if (raf) cancelAnimationFrame(raf);
    raf = null;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
  }

  window.addEventListener('resize', () => {
    if (running) resize();
  });

  return { start, stop, get running() { return running; } };
}

/* ── message entrance ───────────────────────────────────────────────────── */

export function enterMessage(el) {
  if (reduced) return;
  animate(el, {
    opacity: [0, 1],
    translateY: [10, 0],
    duration: 320,
    ease: 'outExpo',
  });
}

export function enterToolCard(el) {
  if (reduced) return;
  animate(el, {
    opacity: [0, 1],
    translateY: [8, 0],
    scaleY: [0.96, 1],
    duration: 300,
    ease: 'outExpo',
  });
}

/* ── the gauge ──────────────────────────────────────────────────────────── */

export function setGauge(el, pct) {
  const circumference = 2 * Math.PI * 50;
  const clamped = Math.max(0, Math.min(100, pct));
  const offset = circumference * (1 - clamped / 100);
  el.style.strokeDashoffset = String(offset);
  el.classList.toggle('warn', clamped >= 60 && clamped < 85);
  el.classList.toggle('crit', clamped >= 85);
}

/* ── a number that counts to its new value ──────────────────────────────── */

export function countTo(el, from, to, format) {
  if (reduced || from === to) {
    el.textContent = format ? format(to) : String(to);
    return;
  }
  const obj = { v: from };
  animate(obj, {
    v: to,
    duration: 420,
    ease: 'outExpo',
    onUpdate: () => {
      el.textContent = format ? format(obj.v) : String(Math.round(obj.v));
    },
  });
}

/* ── a flash on a panel that just changed ───────────────────────────────── */

export function flash(el) {
  if (reduced || !el) return;
  el.classList.remove('flash');
  void el.offsetWidth; // restart the animation
  el.classList.add('flash');
}

/* ── the theme switch: a sweep across the page ──────────────────────────── */

export function themeSweep() {
  if (reduced) return;
  const veil = document.createElement('div');
  veil.style.cssText = `
    position:fixed;inset:0;z-index:90;pointer-events:none;
    background:linear-gradient(90deg,transparent,var(--glow),transparent);
    opacity:0;`;
  document.body.appendChild(veil);
  animate(veil, {
    opacity: [0, 0.22, 0],
    translateX: ['-100%', '100%'],
    duration: 620,
    ease: 'inOutQuad',
    onComplete: () => veil.remove(),
  });
}

/* ── the tab switch ─────────────────────────────────────────────────────── */

export function switchTab(el) {
  if (reduced || !el) return;
  animate(el, {
    opacity: [0.4, 1],
    translateY: [6, 0],
    duration: 260,
    ease: 'outExpo',
  });
}

/* ── pause everything when the tab is hidden ────────────────────────────── */

export function bindVisibility() {
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      engine.pause();
    } else {
      engine.resume();
    }
  });
}

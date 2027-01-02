/* Planets map: the systems around your hub. A system you are in is a wheel with one slice a
   planet: the slice's rim is its state, how far it is filled is its storage. Drag, scroll, click. */
(() => {
  const NS = 'http://www.w3.org/2000/svg', NAMES = { e: 'Extracting', s: 'From stock', f: 'Full', x: 'Stopped' };
  const mem = { get: (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch (_) { return d; } }, set: (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) { /* private mode */ } } };
  const S = (tag, at, into) => { const e = document.createElementNS(NS, tag); for (const k in at) e.setAttribute(k, at[k]); if (into) into.appendChild(e); return e; };
  const H = (tag, cls, text, into) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined && text !== null) e.textContent = text; if (into) into.appendChild(e); return e; };
  const isk = n => { if (n === null || n === undefined) return '—'; const a = Math.abs(n), s = n < 0 ? '−' : ''; return s + (a >= 1e9 ? (a / 1e9).toFixed(2) + 'B' : a >= 1e6 ? (a / 1e6).toFixed(2) + 'M' : a >= 1e3 ? (a / 1e3).toFixed(1) + 'K' : a.toFixed(0)); };
  const lasts = h => h === null || h === undefined ? '14d+' : h < 1 ? 'now' : h < 24 ? Math.floor(h) + 'h' : Math.floor(h / 24) + 'd ' + Math.floor(h % 24) + 'h';
  let cam = null, picked = null;                          // kept while the page refreshes itself
  let stop = null;

  const start = () => {
    if (stop) { stop(); stop = null; }
    const root = document.getElementById('pm'); if (!root) return;
    const M = JSON.parse(document.getElementById('pm-data').textContent);
    const box = root.querySelector('.pm-box'), svg = root.querySelector('svg'), tip = root.querySelector('.pm-tip'), side = root.querySelector('.pm-side');
    let view = M.flat ? mem.get('pm:view', 'flat') : 'true', W = 0, T = 0;
    const layers = Object.assign({ own: true, free: true, gates: true, names: true }, mem.get('pm:layers', {}));
    const P = n => view === 'flat' ? [n.sx, n.sy] : [n.x, n.y];
    const at = n => { const p = P(n); return [(p[0] - cam.x) * cam.k + W / 2, (p[1] - cam.y) * cam.k + T / 2]; };
    const bests = M.nodes.map(n => n.free.length && n.free[0].d || 0).filter(d => d > 0), top = Math.max(1, ...bests), low = Math.min(top, ...bests);
    const size = () => { const r = box.getBoundingClientRect(); W = Math.max(50, r.width); T = Math.max(50, r.height); };

    const fit = () => {
      let pts = M.nodes.filter((n, i) => n.own.length || i === M.hub || (n.j !== null && n.j <= 3));
      if (!pts.length) pts = M.nodes;
      const xs = pts.map(n => P(n)[0]), ys = pts.map(n => P(n)[1]), w = Math.max(...xs) - Math.min(...xs), h = Math.max(...ys) - Math.min(...ys);
      cam = { x: (Math.max(...xs) + Math.min(...xs)) / 2, y: (Math.max(...ys) + Math.min(...ys)) / 2, k: Math.min(W / Math.max(w, .5), T / Math.max(h, .5)) * .82, view };
    };

    // ---------------------------------------------------- drawing
    let marks = [], lines = null, ring = null;
    const slice = (a, b, r) => {
      if (b - a >= Math.PI * 2 - .001) return `M0 ${-r}A${r} ${r} 0 1 1 -.01 ${-r}Z`;
      const p = t => (Math.sin(t) * r).toFixed(2) + ' ' + (-Math.cos(t) * r).toFixed(2);
      return `M0 0L${p(a)}A${r} ${r} 0 ${b - a > Math.PI ? 1 : 0} 1 ${p(b)}Z`;
    };
    const build = () => {
      svg.textContent = ''; marks = [];
      lines = S('path', { class: 'pm-gates' }, svg);
      const under = S('g', {}, svg), over = S('g', {}, svg);
      ring = S('circle', { class: 'pm-ring', r: 31 }, svg);
      M.nodes.forEach((n, i) => {
        const g = S('g', { class: 'pm-node' + (i === M.hub ? ' is-hub' : ''), 'data-i': i }, n.own.length || i === M.hub ? over : under);
        S('circle', { class: 'pm-hit', r: n.own.length ? 24 : 11 }, g);
        const best = n.free.length ? n.free[0].d || 0 : 0;
        const how = top > low ? (best - low) / (top - low) : 1;
        if (best > 0) S('circle', { class: 'pm-free', r: (n.own.length ? 24 : 4) + 6 * how, 'fill-opacity': ((.1 + .45 * how) * (n.own.length ? .4 : 1)).toFixed(2) }, g);
        const own = S('g', { class: 'pm-own' }, g), k = n.own.length;
        n.own.forEach((p, j) => {
          const a = Math.PI * 2 * j / k, b = Math.PI * 2 * (j + 1) / k;
          S('path', { class: 'pm-rim is-' + p.s, d: slice(a, b, 22) }, own);
          S('path', { class: 'pm-back', d: slice(a, b, 18.5) }, own);
          if (p.f) S('path', { class: 'pm-fill is-' + p.s, d: slice(a, b, 18.5 * Math.sqrt(Math.min(100, p.f) / 100)) }, own);
          if (k > 1) S('path', { class: 'pm-cut', d: `M0 0L${(Math.sin(a) * 22).toFixed(2)} ${(-Math.cos(a) * 22).toFixed(2)}` }, own);
        });
        if (i === M.hub) S('rect', { class: 'pm-hub', x: -4, y: -4, width: 8, height: 8, transform: 'rotate(45)' }, g);
        else if (!k) S('circle', { class: 'pm-dot', r: 2.6 }, g);
        const name = S('text', { class: 'pm-name' + (k || i === M.hub ? ' is-mine' : ''), y: k ? 42 : 21 }, g); name.textContent = n.n;
        if (k) {
          const next = Math.min(...n.own.map(p => p.h === null ? 9999 : p.h));
          const t = S('text', { class: 'pm-sub pm-own' + (next < 12 ? ' neg' : next < 48 ? ' warn' : ''), y: 54 }, g); t.textContent = k + ' · ' + lasts(next === 9999 ? null : next);
        }
        marks.push({ g, n });
      });
      for (const k in layers) svg.classList.toggle('no-' + k, !layers[k]);
      root.querySelectorAll('[data-pm-layer]').forEach(b => b.setAttribute('aria-pressed', String(!!layers[b.dataset.pmLayer])));
      root.querySelectorAll('[data-pm-view]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.pmView === view)));
      place();
    };
    const place = () => {
      let d = '';
      for (const [a, b] of M.gates) { const p = at(M.nodes[a]), q = at(M.nodes[b]); d += `M${p[0].toFixed(1)} ${p[1].toFixed(1)}L${q[0].toFixed(1)} ${q[1].toFixed(1)}`; }
      lines.setAttribute('d', d);
      const taken = [];                                   // names that would overlap one already there are left out; yours come first
      const hit = r => taken.some(o => r[0] < o[2] && r[2] > o[0] && r[1] < o[3] && r[3] > o[1]);
      for (const m of marks) { const [x, y] = at(m.n); m.p = [x, y]; m.g.setAttribute('transform', `translate(${x.toFixed(1)} ${y.toFixed(1)})`); if (m.n.own.length) taken.push([x - 24, y - 24, x + 24, y + 24]); }
      for (const m of [...marks].sort((a, b) => b.n.own.length - a.n.own.length || (a.n.j ?? 99) - (b.n.j ?? 99))) {
        const t = m.g.querySelector('.pm-name'), w = m.n.n.length * 3.4 + 2, top = m.p[1] + (m.n.own.length ? 32 : 12), r = [m.p[0] - w, top, m.p[0] + w, top + (m.n.own.length ? 24 : 11)];
        const off = !m.n.own.length && hit(r); t.classList.toggle('is-off', off); if (!off) taken.push(r);
      }
      const sel = picked !== null && marks.find(m => m.n.id === picked);
      ring.style.display = sel ? '' : 'none';
      if (sel) { ring.setAttribute('cx', sel.p[0]); ring.setAttribute('cy', sel.p[1]); }
    };

    // ---------------------------------------------------- the system you clicked
    const show = () => {
      const n = M.nodes.find(x => x.id === picked); side.textContent = ''; if (!n) return;
      const h = H('div', 'pm-h', null, side); H('h2', '', n.n, h); if (n.j !== null) H('span', 'ore-sub', n.j + (n.j === 1 ? ' jump' : ' jumps'), h);
      if (n.own.length) H('h3', '', 'Yours', side);
      n.own.forEach(p => {
        const b = H('button', 'pm-p', null, side); b.type = 'button'; b.dataset.pop = p.u;
        const a = H('span', 'pm-l', null, b); H('b', '', p.n.slice(n.n.length).trim() || p.n, a); H('span', '', p.m, a); H('span', 'num' + (p.h !== null && p.h < 12 ? ' neg' : p.h !== null && p.h < 48 ? ' warn' : ''), lasts(p.h), a);
        const f = H('span', 'pm-f', null, b); H('i', 'sg-' + p.s, null, f).style.width = p.f + '%';
        const c = H('span', 'pm-l dim', null, b); H('span', '', p.w, c); H('span', '', NAMES[p.s] + ' · ' + p.f + '%', c); H('span', 'num', isk(p.d), c);
      });
      if (n.free.length) H('h3', '', 'Unused', side);
      n.free.forEach(p => {
        const b = H('div', 'pm-p is-free', null, side);
        const a = H('span', 'pm-l', null, b); H('b', '', p.n, a); H('span', '', p.m, a); H('span', 'num pos', isk(p.d), a);
        const c = H('span', 'pm-l dim', null, b); H('span', 'pm-t', p.t, c); H('span', 'pm-x', p.x, c); H('span', 'num', p.p + '%', c);
      });
      if (!n.own.length && !n.free.length) H('span', 'ore-empty', 'No planets known', side);
    };
    const pick = id => { picked = id; place(); show(); };

    // ---------------------------------------------------- mouse and touch
    let drag = null;
    const node = e => { const g = e.target.closest && e.target.closest('.pm-node'); return g ? M.nodes[+g.dataset.i] : null; };
    box.addEventListener('pointerdown', e => { if (e.target.closest('[data-map-fit]')) return; drag = { x: e.clientX, y: e.clientY, cx: cam.x, cy: cam.y, n: node(e), moved: false }; box.setPointerCapture(e.pointerId); tip.hidden = true; });
    box.addEventListener('pointermove', e => {
      if (drag) {
        const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
        if (Math.abs(dx) + Math.abs(dy) > 4) drag.moved = true;
        if (drag.moved) { cam.x = drag.cx - dx / cam.k; cam.y = drag.cy - dy / cam.k; place(); }
        return;
      }
      const n = node(e); tip.hidden = !n; if (!n) return;
      const out = [n.n + (n.j !== null ? '  ' + n.j + 'j' : '')];
      n.own.forEach(p => out.push((p.n.slice(n.n.length).trim() || p.n).padEnd(5) + lasts(p.h).padEnd(8) + p.f + '%'));
      if (n.free.length) out.push('Unused ' + n.free.length + ', best ' + isk(n.free[0].d));
      tip.textContent = out.join('\n');
      const r = box.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
      tip.style.left = Math.min(x + 14, W - tip.offsetWidth - 6) + 'px'; tip.style.top = Math.max(4, Math.min(y + 14, T - tip.offsetHeight - 6)) + 'px';
    });
    box.addEventListener('pointerup', () => { if (drag && !drag.moved && drag.n) pick(drag.n.id); drag = null; });
    box.addEventListener('pointercancel', () => { drag = null; });
    box.addEventListener('pointerleave', () => { tip.hidden = true; });
    box.addEventListener('wheel', e => {
      e.preventDefault();
      const r = box.getBoundingClientRect(), mx = e.clientX - r.left - W / 2, my = e.clientY - r.top - T / 2, k = Math.max(4, Math.min(900, cam.k * Math.exp(-e.deltaY * .0015)));
      cam.x += mx / cam.k - mx / k; cam.y += my / cam.k - my / k; cam.k = k; place();
    }, { passive: false });
    root.addEventListener('click', e => {
      const v = e.target.closest('[data-pm-view]'), l = e.target.closest('[data-pm-layer]');
      if (v) { view = v.dataset.pmView; mem.set('pm:view', view); fit(); build(); }
      if (l) { layers[l.dataset.pmLayer] = !layers[l.dataset.pmLayer]; mem.set('pm:layers', layers); build(); }
      if (e.target.closest('[data-map-fit]')) { fit(); place(); }
    });
    const watch = new ResizeObserver(() => { const w = W, t = T; size(); if (W !== w || T !== t) place(); });
    size(); if (!cam || cam.view !== view) fit(); build(); watch.observe(box);
    stop = () => watch.disconnect();
    if (!M.nodes.some(n => n.id === picked)) {             // first the system that stops first, else the hub
      const own = M.nodes.filter(n => n.own.length), soon = n => Math.min(...n.own.map(p => p.h === null ? 9999 : p.h));
      const first = own.sort((a, b) => soon(a) - soon(b))[0] || (M.hub !== null ? M.nodes[M.hub] : null);
      picked = first ? first.id : null;
    }
    place(); show();
  };
  document.addEventListener('cmass:live', start);
  start();
})();

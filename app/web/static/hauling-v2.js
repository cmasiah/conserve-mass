/* Hauling Command Center: ticking cards builds the run, the map and the manifest stay in
   step, a card opens as a drawer. Plain fetch and SVG; nothing loaded from outside. */
(() => {
  const root = document.querySelector('.ore-hud.hv');
  if (!root) return;
  const NS = 'http://www.w3.org/2000/svg';
  const runBox = document.getElementById('hv-run');
  const box = document.getElementById('hv-map');
  const svg = box.querySelector('svg');
  const tip = box.querySelector('.hv-tip'), menu = box.querySelector('.hv-menu');
  const drawer = document.getElementById('hv-drawer');
  const jamForm = document.getElementById('hv-jam-form');
  const mem = {
    get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch (_) { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (_) { /* private mode: nothing kept */ } },
  };
  const el = (tag, attrs, parent) => {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  };
  const mode = root.dataset.mode;
  const start = new URLSearchParams(location.search);
  const state = { hulls: start.get('hulls') || 'auto', avoid: start.getAll('avoid') };

  // ------------------------------------------------------------ the run: selection, reload
  const run = () => runBox.querySelector('.hv-run');
  const back = () => (run() && run().dataset.back) || '/hauling-v2';

  function boardQuery() {
    const p = new URLSearchParams();
    root.querySelectorAll('.hv-pick:checked').forEach(c => { const [what, id] = c.value.split(':'); p.append(what, id); });
    if (![...p.keys()].length) return '';
    state.avoid.forEach(a => p.append('avoid', a));
    if (state.hulls !== 'auto') p.set('hulls', state.hulls);
    return p.toString();
  }

  let seq = 0;
  async function reload() {
    if (mode !== 'board') {                              // a simulation is a page of its own
      const p = new URLSearchParams(location.search);
      p.delete('avoid');
      state.avoid.forEach(a => p.append('avoid', a));
      location.search = p.toString();
      return;
    }
    const q = boardQuery(), n = ++seq;
    runBox.classList.add('is-loading');
    let html;
    try { html = await (await fetch('/hauling-v2/plan' + (q ? '?' + q : ''), { headers: { 'X-Requested-With': 'fetch' } })).text(); }
    catch (_) { runBox.classList.remove('is-loading'); return; }
    if (n !== seq) return;
    runBox.innerHTML = html;
    runBox.classList.remove('is-loading');
    history.replaceState(null, '', '/hauling-v2' + (q ? '?' + q : ''));
    initRun();
  }

  // ------------------------------------------------------------ the map
  let M = null, W = 0, H = 0, marks = [], legs = [], pilots = [], ship = null, bubble = null, flash = null, world = null;
  let ticks = new Set(), focus = null, focusNode = null, beacon = null, nextLeg = null, raf = 0, t0 = 0;
  let tourLeg = null;                                   // the leg the idle tour is flying
  let showCount = () => {};                             // a shared line's "7/22", set as the map is built
  let hauled = [];                                      // pickups already hauled: a still grey line each
  let orbits = [];                                      // in-system jobs: a ship circling the system
  const LAP = 6000;                                     // ms per lap
  const SPAN = 3200;                                    // ms per leg on the tour
  let view = mem.get('hv:view', 'schematic');
  const layers = Object.assign({ jam: true, tether: true, hubs: true, pilots: true, gates: true, names: false }, mem.get('hv:layers', {}));
  const cam = { cx: 0, cy: 0, k: 20 };
  const P = n => (view === 'schematic' && M.schematic) ? [n.sx, n.sy] : [n.x, n.y];
  const S = n => { const p = P(n); return [(p[0] - cam.cx) * cam.k + W / 2, (p[1] - cam.cy) * cam.k + H / 2]; };
  const has = (n, f) => (n.f || '').includes(f);

  function size() { const r = box.getBoundingClientRect(); W = Math.max(50, r.width); H = Math.max(50, r.height); }

  function fit() {
    if (!M || !M.nodes) return;
    let pts = M.jumps.flatMap(j => [M.nodes[j.a], M.nodes[j.b]]).concat((M.stops || []).map(o => M.nodes[o.at]));
    if (!pts.length) pts = M.nodes.filter(n => has(n, 'o') || has(n, 'h')).concat(M.pilots.map(p => M.nodes[p.at]))
      .concat((M.local || []).map(o => M.nodes[o.at]));
    if (!pts.length) pts = M.nodes;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of pts) { const p = P(n); x0 = Math.min(x0, p[0]); y0 = Math.min(y0, p[1]); x1 = Math.max(x1, p[0]); y1 = Math.max(y1, p[1]); }
    cam.cx = (x0 + x1) / 2; cam.cy = (y0 + y1) / 2;
    cam.k = Math.min(W / Math.max(x1 - x0, 4), H / Math.max(y1 - y0, 4)) * 0.7;
  }

  function mark(cls, node) { const g = el('g', { class: cls }, overG); marks.push({ g, node }); return g; }
  let overG = null, nameG = null;

  function build() {
    cancelAnimationFrame(raf);
    svg.textContent = '';
    marks = []; legs = []; pilots = []; orbits = []; ship = bubble = flash = beacon = null; tourLeg = null;
    if (!M || !M.nodes || !M.nodes.length) return;
    world = el('g', {}, svg);
    let d = '';
    for (const [a, b] of M.gates) { const p = P(M.nodes[a]), q = P(M.nodes[b]); d += `M${p[0]} ${p[1]}L${q[0]} ${q[1]}`; }
    el('path', { class: 'g-gates', d }, world);
    d = '';
    for (const n of M.nodes) { const p = P(n); d += `M${p[0]} ${p[1]}h0.0001`; }
    el('path', { class: 'g-dots', d }, world);
    overG = el('g', {}, svg);
    // A pickup already hauled stays on the map, grey and still: no part of the jumps to come.
    const byStop = {};
    for (const o of M.stops || []) (byStop[o.at] = byStop[o.at] || []).push(o);
    hauled = [];
    for (const i in byStop) if (byStop[i].every(o => o.left < 1))
      for (const o of byStop[i]) if (o.at !== o.to) hauled.push({ o, path: el('path', { class: 'leg-hauled' }, overG) });
    bubble = el('circle', { class: 'bubble', r: 0 }, overG);
    // The same jump flown again shares its line: one path per way, labelled with one count
    // (7/22) that follows the ship: the jump it's flying on that line, or the last it flew.
    const ways = {};
    const total = Math.max(0, ...M.jumps.map(j => j.jn || j.n));
    for (const j of M.jumps) {
      const key = j.a + '>' + j.b;
      let w = ways[key];
      if (!w) {
        w = ways[key] = { path: el('path', { class: 'leg' + (j.loaded ? ' is-loaded' : '') }, overG),
                          num: el('text', { class: 'leg-n' }, overG), legs: [], shown: null };
      }
      const L = { j, path: w.path, num: w.num, way: w, k: 0 };
      w.legs.push(L);
      legs.push(L);
    }
    showCount = (w, L) => {
      w.shown = L;
      w.num.textContent = total > 1 ? `${L.j.jn || L.j.n}/${total}` : `${L.j.jn || L.j.n}`;
    };
    const stops = new Set(M.jumps.flatMap(j => [j.a, j.b]));
    M.nodes.forEach((n, i) => {
      if (has(n, 't')) el('circle', { r: 10 }, mark('m-tether', n));
      if (has(n, 'k')) el('circle', { r: 13 }, mark('m-kick', n));
      if (has(n, 'j') || has(n, 'i')) {
        const g = mark('m-jam', n);
        if (has(n, 'i')) el('circle', { r: 12 }, g);
        el('path', { d: 'M-4 -4L4 4M-4 4L4 -4' }, g);
      }
      if (has(n, 'h') || has(n, 'o')) {
        const g = mark('m-hub' + (has(n, 'o') ? ' is-home' : ''), n);
        el('rect', { x: -6.5, y: -6.5, width: 13, height: 13, transform: 'rotate(45)' }, g);
        el('text', { x: 14, y: 3.5 }, g).textContent = n.n;
      } else if (stops.has(i)) {
        const g = mark('m-stop', n);
        el('circle', { r: 7 }, g);
        el('text', { x: 12, y: 3.5 }, g).textContent = n.n;
      } else if (byStop[i]) {
        const g = mark('m-stop' + (byStop[i].every(o => o.left < 1) ? ' is-hauled' : ''), n);
        el('circle', { r: 7 }, g);
        el('text', { x: 12, y: 3.5 }, g).textContent = n.n + (byStop[i].every(o => o.left < 1) ? ' ✓' : '');
      }
    });
    (M.local || []).forEach((o, i) => {                     // structure-to-structure work: round and round
      const n = M.nodes[o.at];
      for (const m of marks) if (m.node === n) m.g.querySelectorAll('text').forEach(t => t.setAttribute('x', 28));   // name clear of the ring
      const g = mark('m-orbit', n);
      el('circle', { class: 'orbit-ring', r: 22 }, g);
      const spin = el('g', { class: 'orbit-spin' }, g);
      el('path', { class: 'orbit-trail', d: 'M0 -22A22 22 0 0 0 -19.05 -11' }, spin);
      el('path', { class: 'orbit-ship', d: 'M0 -5L4 4L0 2L-4 4Z', transform: 'translate(0 -22) rotate(90)' }, spin);
      if (!has(n, 'h') && !has(n, 'o')) el('text', { x: 28, y: 3.5 }, g).textContent = n.n;
      el('text', { class: 'orbit-code', x: 0, y: 36, 'text-anchor': 'middle' }, g).textContent = o.codes.join(' · ');
      orbits.push({ spin, phase: i * 0.37 });
    });
    nameG = el('g', { class: 'm-name' }, overG);
    flash = el('circle', { class: 'flash', r: 16 }, overG);
    beacon = el('circle', { class: 'beacon', r: 18 }, overG);
    M.pilots.forEach((p, i) => {
      const g = el('g', { class: 'm-pilot' }, overG);
      el('path', { d: 'M0 -7L5.5 5L0 2.5L-5.5 5Z' }, g);
      el('text', { x: 8, y: -6 - (i % 3) * 10 }, g).textContent = p.name;
      pilots.push({ p, g });
    });
    ship = el('path', { class: 'ship', d: 'M0 -6L4.5 4.5L0 2L-4.5 4.5Z' }, overG);
    applyLayers();
    place();
    raf = requestAnimationFrame(frame);
  }

  function curve(a, b, k = 0) {                           // bowed to its right, so out and back don't overlap
    const dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy) || 1;
    const bow = Math.min(26, len * 0.12) * (1 + 0.55 * k);   // a repeat of the same jump: a wider arc
    return [a, [(a[0] + b[0]) / 2 - dy / len * bow, (a[1] + b[1]) / 2 + dx / len * bow], b];
  }
  const along = (c, t) => [(1 - t) * (1 - t) * c[0][0] + 2 * (1 - t) * t * c[1][0] + t * t * c[2][0],
                           (1 - t) * (1 - t) * c[0][1] + 2 * (1 - t) * t * c[1][1] + t * t * c[2][1]];

  function place() {
    if (!world) return;
    world.setAttribute('transform', `matrix(${cam.k} 0 0 ${cam.k} ${W / 2 - cam.cx * cam.k} ${H / 2 - cam.cy * cam.k})`);
    // A step picked in the manifest takes the stage: its jump (or its stop) is lit, the rest fades back.
    const FL = focus === null ? null : legs.find(l => l.j.n === focus) || null;
    const lit = new Set(FL ? [M.nodes[FL.j.a], M.nodes[FL.j.b]] : focusNode ? [focusNode] : []);
    svg.classList.toggle('has-focus', focus !== null);
    for (const m of marks) {
      const s = S(m.node);
      m.g.setAttribute('transform', `translate(${s[0]} ${s[1]})`);
      m.g.classList.toggle('is-lit', lit.has(m.node));
    }
    if (beacon) {
      if (focusNode && !FL) { const s = S(focusNode); beacon.setAttribute('cx', s[0]); beacon.setAttribute('cy', s[1]); }
      beacon.classList.toggle('is-on', !!(focusNode && !FL));
    }
    for (const h of hauled) {
      const c = curve(S(M.nodes[h.o.at]), S(M.nodes[h.o.to]));
      h.path.setAttribute('d', `M${c[0][0]} ${c[0][1]}Q${c[1][0]} ${c[1][1]} ${c[2][0]} ${c[2][1]}`);
    }
    nextLeg = null;
    for (const L of legs) {
      L.c = curve(S(M.nodes[L.j.a]), S(M.nodes[L.j.b]), L.k);
      if (!ticks.has(L.j.n) && !nextLeg) nextLeg = L;
    }
    for (const L of legs) {
      const w = L.way;
      if (w.legs[0] !== L) continue;                   // each shared line drawn once
      L.path.setAttribute('d', `M${L.c[0][0]} ${L.c[0][1]}Q${L.c[1][0]} ${L.c[1][1]} ${L.c[2][0]} ${L.c[2][1]}`);
      const mid = along(L.c, 0.5);
      L.num.setAttribute('x', mid[0]); L.num.setAttribute('y', mid[1] + 5.5);
      const done = w.legs.every(x => ticks.has(x.j.n)), on = w.legs.some(x => x.j.n === focus);
      showCount(w, w.legs.find(x => x.j.n === focus) || (tourLeg && tourLeg.way === w && tourLeg) || w.shown
                || w.legs.find(x => !ticks.has(x.j.n)) || w.legs[0]);
      L.path.classList.toggle('is-done', done); L.num.classList.toggle('is-done', done);
      L.path.classList.toggle('is-next', !!nextLeg && nextLeg.way === w);
      L.path.classList.toggle('is-focus', on);
      L.num.classList.toggle('is-focus', on);
    }
    if (FL) overG.insertBefore(FL.path, FL.num);          // drawn over the faded ones
    // each hull sits where its last ticked jump left it
    for (const q of pilots) {
      let at = q.p.at;
      for (const L of legs) if (ticks.has(L.j.n) && L.j.pilots.includes(q.p.name)) at = L.j.b;
      const s = S(M.nodes[at]);
      q.g.style.transform = `translate(${s[0]}px, ${s[1]}px)`;
    }
    const from = FL ? M.nodes[FL.j.a] : focus !== null ? null : nextLeg ? M.nodes[nextLeg.j.a] : null;
    if (from) {
      const s = S(from);
      bubble.setAttribute('cx', s[0]); bubble.setAttribute('cy', s[1]);
      bubble.setAttribute('r', (view === 'true' || !M.schematic) ? M.range * cam.k : 26);
    } else bubble.setAttribute('r', 0);
    names();
  }

  function names() {
    nameG.textContent = '';
    if (!layers.names) return;
    const seen = [];
    for (const n of M.nodes) {
      if (has(n, 'h') || has(n, 'o')) continue;
      const s = S(n);
      if (s[0] < 0 || s[1] < 0 || s[0] > W || s[1] > H) continue;
      seen.push([n, s]);
      if (seen.length > 140) return void (nameG.textContent = '');     // zoomed too far out to read
    }
    for (const [n, s] of seen) el('text', { x: s[0] + 9, y: s[1] + 3 }, nameG).textContent = n.n;
  }

  // Idle tour: with no step picked, the ship flies the whole plan in order, one leg after
  // another (out, loaded run, back, ... home), the leg in flight mildly lit; a short rest, then
  // again. Picking a step stops the tour and flies that step alone. Nothing zooms or moves.
  function setTour(L) {
    if (L === tourLeg) return;
    if (tourLeg) { tourLeg.path.classList.remove('is-tour'); tourLeg.num.classList.remove('is-tour'); }
    tourLeg = L;
    if (L) { L.path.classList.add('is-tour'); L.num.classList.add('is-tour'); showCount(L.way, L); }
  }
  function frame(now) {
    raf = requestAnimationFrame(frame);
    if (!ship) return;
    for (const o of orbits) o.spin.setAttribute('transform', `rotate(${(((now - t0) / LAP + o.phase) % 1) * 360})`);
    let leg;
    if (focus !== null) {
      leg = legs.find(l => l.j.n === focus);
      setTour(null);
    } else {
      const todo = legs.filter(l => l.c && !ticks.has(l.j.n));
      const i = Math.floor((now - t0) / SPAN) % (todo.length + 1);      // + 1: a rest before it starts over
      leg = todo[i] || null;
      setTour(leg);
    }
    if (!leg || !leg.c) { ship.setAttribute('display', 'none'); flash.classList.remove('is-lit'); return; }
    const t = ((now - t0) % SPAN) / SPAN, f = Math.min(1, t / 0.72);
    const e = f < 0.5 ? 2 * f * f : 1 - Math.pow(-2 * f + 2, 2) / 2;
    const p = along(leg.c, e), q = along(leg.c, Math.min(1, e + 0.02));
    const ang = Math.atan2(q[1] - p[1], q[0] - p[0]) * 180 / Math.PI + 90;
    ship.removeAttribute('display');
    ship.setAttribute('transform', `translate(${p[0]} ${p[1]}) rotate(${ang})`);
    const lit = t > 0.72 && t < 0.98;
    if (lit) {                                             // follows the system if the map is moved meanwhile
      flash.setAttribute('cx', leg.c[2][0]); flash.setAttribute('cy', leg.c[2][1]);
      flash.classList.add('is-lit');
    } else flash.classList.remove('is-lit');
  }

  function applyLayers() {
    for (const k in layers) svg.classList.toggle('no-' + k, !layers[k]);
    root.querySelectorAll('[data-layer]').forEach(b => b.setAttribute('aria-pressed', layers[b.dataset.layer] ? 'true' : 'false'));
    root.querySelectorAll('[data-view]').forEach(b => b.setAttribute('aria-pressed', b.dataset.view === view ? 'true' : 'false'));
  }

  function nearest(px, py, reach) {
    let best = null, bd = reach * reach;
    for (const n of M ? M.nodes : []) { const s = S(n), d = (s[0] - px) ** 2 + (s[1] - py) ** 2; if (d < bd) { bd = d; best = n; } }
    return best;
  }
  // Simulating: a click on a system fills the form. Courier: pickup first, then the drop-off,
  // then each in turn. Bulk: each click adds a pickup row, ready for its m³ or Janice link.
  const simForm = () => root.querySelector('.hv-simform');
  const simKind = () => { const f = simForm(); return f ? (f.elements.kind || {}).value || '' : ''; };
  const simField = name => { const f = simForm(); if (!f) return null;
    const el = f.elements[name]; return el && el.tagName ? el : null; };
  const rowsBox = () => root.querySelector('.hv-rows');
  function addRow(name) {                                  // the row for this system (an empty one, or a new one)
    const box = rowsBox(); if (!box) return null;
    const rows = [...box.querySelectorAll('.hv-prow')];
    const sys = r => r.querySelector('[name="ps"]'), amt = r => r.querySelector('[name="pv"]');
    let row = name ? rows.find(r => sys(r).value.trim().toLowerCase() === name.toLowerCase()) : null;
    if (!row) row = rows.find(r => !sys(r).value.trim() && !amt(r).value.trim());
    if (!row) {
      row = rows[rows.length - 1].cloneNode(true);
      sys(row).value = ''; amt(row).value = '';
      rows[rows.length - 1].after(row);
    }
    if (name) { sys(row).value = name; flashField(sys(row)); amt(row).focus(); } else sys(row).focus();
    showRead(amt(row));
    return row;
  }
  // A pasted list of pickups, "System m³" a line (tabs or spaces: two spreadsheet columns work),
  // filled into the rows: a system already there gets its amount replaced. Returns how many.
  const AMOUNT = /^(?:[\d.,]+[kmb]?|https?:\/\/\S*janice\S*|\S*janice\S*)$/i;
  function fillRows(text) {
    const box = rowsBox(); if (!box) return 0;
    let n = 0;
    for (const raw of String(text || '').replace(/;/g, '\n').split(/\r?\n/)) {
      let parts = raw.trim().split(/\s+/).filter(Boolean);
      if (parts.length > 1 && /^m[3³]$/i.test(parts[parts.length - 1])) parts = parts.slice(0, -1);
      if (!parts.length) continue;
      const amount = parts.length > 1 && AMOUNT.test(parts[parts.length - 1]) ? parts.pop() : '';
      const name = parts.join(' ').replace(/[:,]$/, '');
      if (!name) continue;
      const row = addRow(name);
      row.querySelector('[name="pv"]').value = amount;
      showRead(row.querySelector('[name="pv"]'));
      n += 1;
    }
    return n;
  }
  // What a typed m³ or ISK value will be read as, shown under its box as they type. Both ways of
  // writing separators are taken (825,448.6 = 825.448,6 = 825448,6), so the customer sees which
  // one it was before asking for a quote. The rules are parse_cargo's (app/utils.py); null when
  // it isn't a number (a Janice link).
  function readAmount(text) {
    let t = String(text || '').trim().toLowerCase().replace(/(isk|m3|m³)$/, '').replace(/[\s_'’]/g, '');
    const mult = { k: 1e3, m: 1e6, b: 1e9, t: 1e12 }[t.slice(-1)] || 1;
    if (mult !== 1) t = t.slice(0, -1);
    if (!/^[\d.,]+$/.test(t) || !/\d/.test(t)) return null;
    const commas = t.split(',').length - 1, dots = t.split('.').length - 1;
    if (commas && dots) {                                  // both: the last one is the decimal point
      const dec = t.lastIndexOf(',') > t.lastIndexOf('.') ? ',' : '.';
      if ((dec === ',' ? commas : dots) > 1) return null;
      t = t.split(dec === ',' ? '.' : ',').join('').replace(',', '.');
    } else if (commas + dots > 1) {                        // one kind, several times: between thousands
      if (dots && !/^\d{1,3}(\.\d{3})+$/.test(t)) return null;
      t = t.replace(/[.,]/g, '');
    } else if (commas + dots === 1) {                      // 343,702 is thousands; 825448,6 and 0,500 are decimals
      const [head, tail] = t.split(/[.,]/);
      t = mult === 1 && tail.length === 3 && /^[1-9]\d{0,2}$/.test(head) ? head + tail : head + '.' + tail;
    }
    const v = parseFloat(t) * mult;
    return isFinite(v) && v >= 0 ? v : null;
  }
  const shortAmount = v => {                               // 825.45K, 8.25M: never more than two decimals, so no dot can be misread
    const [per, unit] = v >= 1e9 ? [1e9, 'B'] : v >= 1e6 ? [1e6, 'M'] : v >= 1e3 ? [1e3, 'K'] : [1, ''];
    return String(+(v / per).toFixed(2)) + unit;
  };
  const READ = '.hv-simform [name="pv"], .hv-simform [name="m3"], .hv-simform [name="collateral"]';
  function showRead(input) {
    const host = input.closest('.hv-prow, .ore-f'); if (!host) return;
    let out = host.querySelector('.hv-read');
    const v = readAmount(input.value);
    if (v == null) { if (out) out.hidden = true; return; }
    if (!out) { out = document.createElement('output'); out.className = 'hv-read'; host.appendChild(out); }
    out.hidden = false;
    out.textContent = '= ' + shortAmount(v) + (input.name === 'collateral' ? ' ISK' : ' m³');
  }
  const showReads = () => root.querySelectorAll(READ).forEach(showRead);
  root.addEventListener('input', e => { if (e.target.matches(READ)) showRead(e.target); });
  showReads();
  window.hvReadAmount = readAmount;
  root.addEventListener('paste', e => {                    // a list pasted straight into a pickup box
    if (!e.target.closest('.hv-prow input')) return;
    const text = (e.clipboardData || window.clipboardData).getData('text');
    if (!/[\n\t]/.test(text.trim())) return;               // one value: an ordinary paste
    e.preventDefault();
    fillRows(text);
  });
  let fillTurn = 'frm';
  const flashField = f => { f.classList.add('is-set'); setTimeout(() => f.classList.remove('is-set'), 900); };
  function setField(name, value) {
    const f = simField(name);
    if (!f) return false;
    if (f.tagName === 'SELECT') {
      const opt = [...f.options].find(o => (o.value || o.text).toLowerCase() === value.toLowerCase());
      const other = simField('to_other');
      if (!opt && !(other && f.dataset.dest !== undefined)) return false;
      f.value = opt ? opt.value || opt.text : '__other__';              // not a hub: Destination · Other
      if (other) { other.value = opt ? '' : value; other.closest('[data-dest-other]').hidden = !!opt; }
    } else f.value = value;
    flashField(f);
    fillTurn = name === 'frm' ? 'to' : 'frm';
    return true;
  }
  function addPickup(value) {
    if (simKind() === 'bulk') return !!addRow(value);
    return setField('frm', value);
  }
  function fillFrom(value) {
    const kind = simKind();
    if (kind === 'bulk') return addPickup(value);
    const a = simField('frm'), b = simField('to');
    if (!a || !b) return false;
    return setField(!a.value.trim() ? 'frm' : !b.value.trim() ? 'to' : fillTurn, value);
  }
  // Bulk on the customer site: every pickup with a system needs its m³ or a Janice link.
  function checkPickups() {
    const box = rowsBox(), need = root.querySelector('.hv-need');
    if (!box || !need) return true;
    let missing = 0;
    box.querySelectorAll('.hv-prow').forEach(r => {
      const sys = r.querySelector('[name="ps"]').value.trim(), amt = r.querySelector('[name="pv"]').value.trim();
      const bad = !!sys && !amt;
      r.classList.toggle('is-missing', bad);
      missing += bad;
    });
    need.hidden = !missing;
    return !missing;
  }
  root.addEventListener('submit', e => {
    if (!e.target.matches('.hv-simform') || !root.querySelector('.hv-need')) return;
    if (!checkPickups()) {
      e.preventDefault();
      const first = root.querySelector('.hv-prow.is-missing [name="pv"]');
      if (first) first.focus();
    }
  }, true);
  root.addEventListener('input', e => {                                // the outline clears as soon as it is filled
    if (e.target.closest('.hv-prow') && root.querySelector('.hv-prow.is-missing')) checkPickups();
  });
  root.addEventListener('change', e => {                               // Destination: Other shows the system box
    if (!e.target.matches('[data-dest]')) return;
    const box = root.querySelector('[data-dest-other]'), on = e.target.value === '__other__';
    box.hidden = !on;
    if (on) box.querySelector('input').focus();
  });
  const local = e => { const r = box.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };

  function zoomAt(px, py, f) {
    const k = Math.max(1.5, Math.min(400, cam.k * f));
    const wx = (px - W / 2) / cam.k + cam.cx, wy = (py - H / 2) / cam.k + cam.cy;
    cam.k = k; cam.cx = wx - (px - W / 2) / k; cam.cy = wy - (py - H / 2) / k;
    place();
  }
  box.addEventListener('wheel', e => { e.preventDefault(); const [x, y] = local(e); zoomAt(x, y, e.deltaY < 0 ? 1.18 : 1 / 1.18); }, { passive: false });
  let drag = null;
  box.addEventListener('pointerdown', e => {
    if (e.button !== 0 || e.target.closest('.hv-menu, [data-map-fit]')) return;
    menu.hidden = true;
    drag = { x: e.clientX, y: e.clientY, moved: false };
    box.setPointerCapture(e.pointerId);
  });
  box.addEventListener('pointermove', e => {
    const [x, y] = local(e);
    if (drag) {
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      if (Math.abs(dx) + Math.abs(dy) > 2) { drag.moved = true; box.classList.add('is-drag'); }
      cam.cx -= dx / cam.k; cam.cy -= dy / cam.k; drag.x = e.clientX; drag.y = e.clientY;
      tip.hidden = true;
      return place();
    }
    const n = nearest(x, y, 12);
    if (!n) { tip.hidden = true; return; }
    const tags = [has(n, 'o') ? 'HOME' : has(n, 'h') ? 'HUB' : '', has(n, 't') ? 'TETHER' : '', has(n, 'k') ? 'KICK-OUT' : '',
                  has(n, 'i') ? 'INCURSION' : has(n, 'j') ? 'JAMMED' : ''].filter(Boolean);
    const i = M.nodes.indexOf(n);                          // how far each hull is from here, nearest first
    const far = M.pilots.filter(p => p.ly).map(p => [p.ly[i], p.name]).sort((a, b) => a[0] - b[0])
      .map(([ly, name]) => `${name} · ${ly ? ly.toFixed(1) + ' LY' : 'here'}${ly > M.range ? ' · out of range' : ''}`);
    // What's there for the work under review: how much, how much of it is gone, still to accept.
    const m3 = v => Math.round(v).toLocaleString('en-US') + ' m³';
    const sum = k => (M.stops || []).filter(o => o.at === i).reduce((a, o) => a + o[k], 0);
    const all = sum('m3'), left = sum('left'), wait = sum('wait'), here = [];
    if (all) {
      here.push(left < 1 ? `${m3(all)} · hauled` : left < all - 1 ? `${m3(left)} left of ${m3(all)}` : `${m3(all)} to haul`);
      if (wait) here.push(wait < all - 1 ? `${m3(wait)} not accepted yet` : 'not accepted yet');
    }
    tip.textContent = [[n.n, n.s.toFixed(1)].concat(tags).join(' · ')].concat(here, far).join('\n');
    tip.style.left = Math.min(x + 12, W - 230) + 'px'; tip.style.top = (y + 14) + 'px';
    tip.hidden = false;
  });
  const drop = e => {
    if (!drag) return;
    const moved = drag.moved; drag = null; box.classList.remove('is-drag');
    if (moved || e.type !== 'pointerup') return;
    const [x, y] = local(e), n = nearest(x, y, 12);          // a click on a stop focuses its step
    if (!n) return;
    if (fillFrom(n.n)) return;
    const i = M.nodes.indexOf(n), L = legs.find(l => l.j.b === i && !ticks.has(l.j.n)) || legs.find(l => l.j.b === i || l.j.a === i);
    if (L) setFocus(L.j.n, true);
  };
  box.addEventListener('pointerup', drop); box.addEventListener('pointercancel', drop);
  box.addEventListener('pointerleave', () => { tip.hidden = true; });
  box.addEventListener('dblclick', () => { fit(); place(); });
  const foot = box.querySelector('.hs-tracker'), fitB = box.querySelector('[data-map-fit]');       // the customer's order strip: Fit sits above it
  if (foot && fitB) new ResizeObserver(() => { fitB.style.bottom = foot.offsetHeight ? foot.offsetHeight + 20 + 'px' : ''; }).observe(foot);
  let destPilots = null;                             // who can take Set destination: asked for once
  const esc = window.cmassEsc || (v => String(v).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])));
  const recentDest = () => { try { return (JSON.parse(localStorage.getItem('ig-dest-recent')) || []).map(String); } catch (_) { return []; } };
  box.addEventListener('contextmenu', e => {
    const [x, y] = local(e), n = nearest(x, y, 14);
    if (!n) return;
    e.preventDefault();
    tip.hidden = true;
    menu.querySelector('.hv-menu-name').textContent = n.n;
    menu.dataset.id = n.id;
    const kind = simKind();
    const act = (name, hide) => { const b = menu.querySelector(`[data-act="${name}"]`); if (b) b.hidden = hide; return b; };
    act('from', !kind || kind === 'old');
    act('to', !(kind === 'courier' || kind === 'bulk'));
    menu.dataset.name = n.n;
    const jamBtn = act('jam', has(n, 'j') || has(n, 'i'));
    if (jamBtn) { jamBtn.textContent = 'Mark jammed'; jamBtn.classList.remove('is-ask'); }
    act('clear', !has(n, 'j'));
    act('avoid', !(M.jumps.length) || state.avoid.includes(String(n.id)));
    const dest = act('dest', false);                 // in game: only drawn once a character granted it
    if (dest) { dest.textContent = 'Set destination'; dest.disabled = false; dest.classList.remove('ig-ok', 'ig-no'); }
    const oldSub = menu.querySelector('.hv-menu-sub'); if (oldSub) oldSub.remove();
    if (![...menu.querySelectorAll('button')].some(b => !b.hidden)) return;
    menu.style.left = Math.min(x, W - 180) + 'px'; menu.style.top = Math.min(y, H - 120) + 'px';
    menu.hidden = false;
  });
  menu.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.act === 'jam' && !b.classList.contains('is-ask')) {     // asked once before it reroutes everything
      b.classList.add('is-ask'); b.textContent = `Jam ${menu.dataset.name}?`;
      return;
    }
    if (b.dataset.to !== undefined) {                // one character's client (or '' = the one that is running)
      if (b.disabled) return;
      b.disabled = true;
      const body = new FormData();
      body.append('csrf', menu.querySelector('[data-act="dest"]').dataset.csrf); body.append('destination_id', menu.dataset.id);
      if (b.dataset.to) body.append('to', b.dataset.to);
      const say = (text, ok) => {
        b.textContent = text; b.classList.add(ok ? 'ig-ok' : 'ig-no');
        setTimeout(() => { menu.hidden = true; }, ok ? 1400 : 2600);
      };
      fetch('/game/waypoint', { method: 'POST', body, headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' })
        .then(r => r.json().catch(() => ({ ok: false, error: 'No answer' })))
        .then(d => {
          if (d.ok && b.dataset.to) {                // remembered: the two you use most recently lead the list
            const was = recentDest().filter(x => x !== b.dataset.to);
            try { localStorage.setItem('ig-dest-recent', JSON.stringify([b.dataset.to, ...was].slice(0, 2))); } catch (_) { /* private mode */ }
          }
          say(d.ok ? 'Sent to ' + d.to : (d.error || 'Not sent'), !!d.ok);
        })
        .catch(() => say('Not sent', false));
      return;
    }
    if (b.dataset.act === 'dest') {                  // whose autopilot: the two used last, the running client, or a search
      if (menu.querySelector('.hv-menu-sub')) return;
      const sub = document.createElement('div');
      sub.className = 'hv-menu-sub';
      menu.appendChild(sub);
      const draw = () => {
        const all = destPilots || [], rec = recentDest().map(id => all.find(p => String(p.id) === id)).filter(Boolean);
        const q = (sub.querySelector('input') || {}).value || '';
        const rest = all.filter(p => !rec.includes(p) && (!q || p.name.toLowerCase().includes(q.toLowerCase()))).slice(0, 6);
        const btn = p => `<button type="button" data-to="${p.id}">${esc(p.name)}</button>`;
        const had = sub.querySelector('input');
        sub.innerHTML = rec.map(btn).join('') + '<button type="button" data-to="">The client that is running</button>'
          + (all.length > rec.length ? '<input type="search" class="hv-menu-q" placeholder="Search.." aria-label="Other character">' : '')
          + `<div class="hv-menu-more">${q || all.length - rec.length <= 6 ? rest.map(btn).join('') : ''}</div>`;
        const box = sub.querySelector('input');
        if (box) { box.value = q; if (had) { box.focus(); box.setSelectionRange(q.length, q.length); } }
        menu.style.top = Math.max(0, Math.min(parseFloat(menu.style.top) || 0, H - menu.offsetHeight - 4)) + 'px';
      };
      sub.addEventListener('input', draw);
      if (destPilots) draw();
      else {
        sub.textContent = '…';
        fetch('/game/pilots', { credentials: 'same-origin' }).then(r => r.json()).then(d => { destPilots = d.pilots || []; draw(); })
          .catch(() => { destPilots = []; draw(); });
      }
      return;
    }
    menu.hidden = true;
    const id = menu.dataset.id;
    if (b.dataset.act === 'from') return void (simKind() === 'bulk' ? addPickup(menu.dataset.name) : setField('frm', menu.dataset.name));
    if (b.dataset.act === 'to') return void setField('to', menu.dataset.name);
    if (b.dataset.act === 'avoid') { state.avoid.push(id); return reload(); }
    if (!jamForm) return;
    jamForm.elements.system_id.value = id;
    jamForm.elements.on.value = b.dataset.act === 'jam' ? '1' : '0';
    jamForm.elements.back.value = back();
    jamForm.submit();
  });
  new ResizeObserver(() => { size(); place(); }).observe(box);

  // ------------------------------------------------------------ the manifest
  const tickKey = () => 'hv:ticks:' + ((run() && run().dataset.query) || '');

  function setFocus(n, scroll) {
    focus = focus === n && !scroll ? null : n;
    focusNode = null;
    runBox.querySelectorAll('.hv-step').forEach(li => {
      const on = focus !== null && Number(li.dataset.step) === focus;
      li.classList.toggle('is-focus', on);
      if (on && li.dataset.system && M) focusNode = M.nodes.find(x => x.n === li.dataset.system) || null;
    });
    runBox.classList.toggle('has-focus', focus !== null);
    t0 = performance.now();
    if (scroll) { const li = runBox.querySelector(`.hv-step[data-step="${n}"]`); if (li) li.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); }
    const L = legs.find(l => l.j.n === focus);
    if (!L && focusNode && !scroll) { const s = S(focusNode); if (s[0] < 20 || s[1] < 20 || s[0] > W - 20 || s[1] > H - 20) { const p = P(focusNode); cam.cx = p[0]; cam.cy = p[1]; } }
    if (L && !scroll) {                                   // bring the leg into view if it is off the map
      const a = S(M.nodes[L.j.a]), b = S(M.nodes[L.j.b]), off = p => p[0] < 20 || p[1] < 20 || p[0] > W - 20 || p[1] > H - 20;
      if (off(a) || off(b)) { const p = P(M.nodes[L.j.a]), q = P(M.nodes[L.j.b]); cam.cx = (p[0] + q[0]) / 2; cam.cy = (p[1] + q[1]) / 2; }
    }
    place();
  }

  function paintTicks(glide) {
    let next = null;
    runBox.querySelectorAll('.hv-step').forEach(li => {
      const n = Number(li.dataset.step), done = ticks.has(n);
      li.classList.toggle('is-done', done);
      const c = li.querySelector('.hv-tick'); if (c) c.checked = done;
      if (!done && next === null) next = n;
      li.classList.toggle('is-next', n === next);
    });
    if (glide) { svg.classList.add('is-glide'); setTimeout(() => svg.classList.remove('is-glide'), 800); }
    t0 = performance.now();
    place();
  }

  function initRun() {
    const src = document.getElementById('hv-map-data');
    try { M = JSON.parse(src ? src.textContent : '{}'); } catch (_) { M = null; }
    if (M && !M.nodes) M = null;
    ticks = new Set(mem.get(tickKey(), []));
    focus = null; focusNode = null;
    runBox.classList.remove('has-focus');
    size(); fit(); build(); paintTicks(false);
  }

  // ------------------------------------------------------------ clicks
  root.addEventListener('change', e => {
    const t = e.target;
    if (t.classList.contains('hv-pick')) { t.closest('.hv-card').classList.toggle('is-on', t.checked); return reload(); }
    if (t.classList.contains('hv-tick')) {
      const n = Number(t.value);
      if (t.checked) ticks.add(n); else ticks.delete(n);
      mem.set(tickKey(), [...ticks]);
      paintTicks(true);
    }
  });

  async function copy(text, btn) {
    await window.cmassCopy(text);
    const old = btn.textContent; btn.textContent = 'Copied'; setTimeout(() => { btn.textContent = old; }, 1200);
  }

  // Fuel panel: an isotope's spare total lights up its stacks on hover, and shows only them on click.
  function isotopes(name, only) {
    drawer.querySelectorAll('[data-iso-row]').forEach(tr => {
      const mine = tr.dataset.isoRow === name;
      tr.hidden = !!(only && !mine);
      tr.classList.toggle('is-iso', !only && !!name && mine);
      tr.classList.toggle('is-off', !only && !!name && !mine);
    });
  }
  if (drawer) {
    const picked = () => (drawer.querySelector('.hv-iso[aria-pressed="true"]') || { dataset: {} }).dataset.iso;
    const light = e => {
      const b = e.target.closest('.hv-iso');
      if (b && !picked()) isotopes(e.type === 'pointerover' || e.type === 'focusin' ? b.dataset.iso : null, false);
    };
    ['pointerover', 'pointerout', 'focusin', 'focusout'].forEach(t => drawer.addEventListener(t, light));
    drawer.addEventListener('click', e => {
      const b = e.target.closest('.hv-iso');
      if (!b) return;
      const on = b.getAttribute('aria-pressed') !== 'true';
      drawer.querySelectorAll('.hv-iso').forEach(x => x.setAttribute('aria-pressed', String(on && x === b)));
      isotopes(on ? b.dataset.iso : null, on);
    });
  }

  async function openCard(key) {
    let html;
    const url = key === 'fuel' ? '/hauling-v2/fuel?' : '/hauling-v2/card?key=' + encodeURIComponent(key) + '&';
    try {
      const r = await fetch(url + 'back=' + encodeURIComponent(back()), { headers: { 'X-Requested-With': 'fetch' } });
      if (!r.ok) return;
      html = await r.text();
    } catch (_) { return; }
    drawer.innerHTML = html;
    drawer.hidden = false;
    if (window.cmassSortable) window.cmassSortable(drawer);
  }

  root.addEventListener('click', e => {
    const t = e.target;
    const pick = sel => t.closest(sel);
    let b;
    if ((b = pick('[data-view]'))) { view = b.dataset.view; mem.set('hv:view', view); fit(); build(); paintTicks(false); return; }
    if (pick('[data-map-fit]')) { fit(); place(); return; }
    if ((b = pick('[data-layer]'))) { layers[b.dataset.layer] = !layers[b.dataset.layer]; mem.set('hv:layers', layers); applyLayers(); place(); return; }
    if ((b = pick('[data-hulls]'))) { state.hulls = b.dataset.hulls; return reload(); }
    if ((b = pick('[data-unavoid]'))) { state.avoid = state.avoid.filter(a => a !== b.dataset.unavoid); return reload(); }
    if ((b = pick('[data-copy]'))) return copy(b.dataset.copy, b);
    if (pick('[data-addrow]')) return void addRow('');
    if ((b = pick('[data-pasterows]'))) {
      const box = rowsBox().querySelector('[data-pastebox]');
      box.hidden = !box.hidden;
      b.setAttribute('aria-expanded', String(!box.hidden));
      if (!box.hidden) box.querySelector('textarea').focus();
      return;
    }
    if ((b = pick('[data-fillrows]'))) {
      const box = b.closest('[data-pastebox]'), area = box.querySelector('textarea');
      if (fillRows(area.value)) {
        area.value = ''; box.hidden = true;
        rowsBox().querySelector('[data-pasterows]').setAttribute('aria-expanded', 'false');
      }
      return;
    }
    if ((b = pick('[data-delrow]'))) {
      const row = b.closest('.hv-prow'), all = rowsBox().querySelectorAll('.hv-prow');
      if (all.length > 1) row.remove(); else { row.querySelectorAll('input').forEach(i => { i.value = ''; }); showReads(); }
      return;
    }
    if ((b = pick('[data-card]'))) return openCard(b.dataset.card);
    if (pick('[data-fuel]')) return openCard('fuel');
    if (drawer && pick('[data-close]')) { drawer.hidden = true; return; }
    if (pick('.hv-tickbox, form, button, a, summary, select, input')) return;
    if ((b = pick('.hv-step'))) setFocus(Number(b.dataset.step), false);
  });
  root.addEventListener('mouseover', e => {
    const li = e.target.closest('.hv-step.hv-jump');
    const n = li ? Number(li.dataset.step) : null;
    if (focus !== null) return;                           // a picked step holds the stage
    for (const L of legs) L.path.classList.toggle('is-focus', L.j.n === n);
  });
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if ((!drawer || drawer.hidden) && menu.hidden && focus !== null) setFocus(focus, false);      // back to the whole plan
    if (drawer) drawer.hidden = true;
    menu.hidden = true;
  });
  document.addEventListener('pointerdown', e => {          // a click anywhere outside the drawer closes it
    if (drawer && !drawer.hidden && !e.target.closest('#hv-drawer, [data-card], [data-fuel]')) drawer.hidden = true;
  });
  document.addEventListener('pointerdown', e => { if (!menu.hidden && !e.target.closest('.hv-menu')) menu.hidden = true; });

  initRun();
  window.hvMapReload = initRun;                    // the customer site's order tracker swaps the map's data, then calls this
  // pilot positions, fatigue and incursions refresh behind the page; the next load shows them
  if (mode !== 'jump' && !root.dataset.portal) fetch('/hauling-v2/live', { headers: { 'X-Requested-With': 'fetch' } }).catch(() => {});
})();

// Why this price: a pop-out with the steps, the loads and a what-if on the same formula the engine uses.
(() => {
  const fmt = n => Math.round(n).toLocaleString('en-US');
  const pct = x => (x >= 0 ? '+' : '−') + Math.abs(x * 100).toFixed(1) + '%';
  function recalc(dlg) {
    const m = JSON.parse(dlg.dataset.whatif || '{}');
    const inp = k => dlg.querySelector(`[data-wi="${k}"]`);
    const out = (k, v, cls) => { const el = dlg.querySelector(`[data-wo="${k}"]`); if (!el) return; el.textContent = v; if (cls !== undefined) el.className = 'num ' + cls; };
    const flat = parseFloat(inp('flat').value);
    let price = m.price, floored = false;
    if (flat >= 0 && inp('flat').value !== '') price = flat * m.m3;
    else if (m.formula) {
      const u = (parseFloat(inp('undercut').value) || 0) / 100;
      const h = inp('handling') ? (parseFloat(inp('handling').value) || 0) / 100 : 0;
      const steps = inp('steps').value === '1';
      let t = m.loads.reduce((a, [c, st]) => a + c * (1 - u) * (1 + (steps ? st : 0)), 0) * (1 + h);
      if (t < m.floor) { t = m.floor; floored = true; }
      price = m.discount ? Math.max(m.floor, t * (1 - m.discount)) : t;
    }
    const total = price + (m.fee || 0), now = m.price + (m.fee || 0), profit = total - m.fuel;
    out('price', fmt(total)); out('per', m.m3 ? fmt(total / m.m3) + '/m³' : '');
    out('vs', m.competitor ? pct(total / m.competitor - 1) : '—');
    out('delta', (total >= now ? '+' : '−') + fmt(Math.abs(total - now)), total >= now ? 'pos' : 'neg');
    out('profit', fmt(profit), profit >= 0 ? 'pos' : 'neg'); out('margin', total ? pct(profit / total).replace('+', '') + ' of price' : '');
    dlg.querySelector('[data-wo="floor"]').hidden = !floored;
    dlg.querySelector('[data-wo="loss"]').hidden = profit >= 0;
  }
  document.addEventListener('click', e => {
    const open = e.target.closest('[data-why]');
    if (open) { const d = open.parentElement.querySelector('dialog.hv-why-dlg'); if (d) { d.showModal(); recalc(d); } return; }
    const dlg = e.target.closest('dialog.hv-why-dlg');
    if (!dlg) return;
    if (e.target.closest('[data-why-close]') || e.target === dlg) return dlg.close();      // the X, or the backdrop
    if (e.target.closest('[data-wi-reset]')) {
      dlg.querySelectorAll('[data-wi]').forEach(i => { i.value = i.defaultValue ?? i.value; if (i.tagName === 'SELECT') i.value = '1'; });
      recalc(dlg);
    }
  });
  document.addEventListener('input', e => { const d = e.target.closest('dialog.hv-why-dlg'); if (d) recalc(d); });
})();

// A form marked data-unsaved says so when edited and asks before the page is left (pricing saves on the Save button).
(() => {
  document.querySelectorAll('form[data-unsaved]').forEach(f => {
    let dirty = false;
    const tag = f.querySelector('.hv-unsaved');
    f.addEventListener('input', () => { dirty = true; if (tag) tag.hidden = false; });
    f.addEventListener('submit', () => { dirty = false; });
    window.addEventListener('beforeunload', e => { if (dirty) { e.preventDefault(); e.returnValue = ''; } });
  });
})();

// Pair quote: two jobs running opposite ways, one price. Typing a return discount redoes the
// return price, the total and the profit; Copy quote puts the lines a customer reads on the clipboard.
(() => {
  const isk = v => { const a = Math.abs(v); return a >= 1e9 ? (v / 1e9).toFixed(2) + 'B' : a >= 1e6 ? (v / 1e6).toFixed(2) + 'M' : Math.round(v).toLocaleString(); };
  const sums = box => {
    const disc = Math.min(100, Math.max(0, parseFloat((box.querySelector('[data-pair-disc]') || {}).value) || 0)) / 100;
    const out = +box.dataset.out, back = Math.round(+box.dataset.back * (1 - disc)), fuel = +box.dataset.pairFuel;
    return { disc, out, back, total: out + back, profit: out + back - fuel };
  };
  document.addEventListener('input', e => {
    const box = e.target.closest && e.target.matches('[data-pair-disc]') && e.target.closest('[data-pairq]'); if (!box) return;
    const q = sums(box);
    const total = box.querySelector('[data-pair-total]');
    total.textContent = q.total.toLocaleString(); total.dataset.clip = String(q.total);
    box.querySelector('[data-pair-side="back"] [data-pair-price]').textContent = isk(q.back) + (q.disc ? ` (−${Math.round(q.disc * 100)}%)` : '');
    const p = box.querySelector('[data-pair-profit]'); p.textContent = isk(q.profit); p.classList.toggle('neg', q.profit < 0); p.classList.toggle('pos', q.profit >= 0);
  });
  document.addEventListener('click', async e => {
    const b = e.target.closest && e.target.closest('[data-pair-copy]'); if (!b) return;
    const box = b.closest('[data-pairq]'), q = sums(box);
    const lines = [...box.querySelectorAll('[data-pair-side]')].map(r => [...r.children].slice(1).map(c => c.textContent.trim()).join(' · '));
    const text = `Two-way haul${box.dataset.who ? ' for ' + box.dataset.who : ''}\n${lines.join('\n')}\nTotal: ${isk(q.total)} ISK`;
    await window.cmassCopy(text);
    b.classList.add('is-copied'); setTimeout(() => b.classList.remove('is-copied'), 1100);
  });
})();

// Pair quote → one link for the customer: saves the price and discount, copies the link.
(() => {
  document.addEventListener('click', async e => {
    const b = e.target.closest && e.target.closest('[data-pair-link]'); if (!b) return;
    const box = b.closest('[data-pairq]');
    const fd = new FormData();
    fd.append('csrf', b.dataset.csrf); fd.append('out', b.dataset.out); fd.append('back', b.dataset.back);
    fd.append('discount', (box.querySelector('[data-pair-disc]') || {}).value || '');
    const was = b.textContent; b.textContent = 'Saving…';
    try {
      const r = await fetch('/hauling-v2/pair/link', { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } });
      const d = await r.json();
      if (!r.ok || !d.url) throw new Error(d.error || 'Not saved');
      await window.cmassCopy(d.url);
      const row = box.querySelector('[data-pair-url]');
      row.hidden = false; row.querySelector('[data-pair-url-text]').textContent = d.url;
      row.querySelector('[data-pair-url-text]').dataset.clip = d.url;
      row.querySelector('[data-pair-view]').href = '/hauling-v2/preview?key=pair:' + d.id;
      b.textContent = '✓ Link copied';
    } catch (err) { b.textContent = String(err.message || 'Not saved, try again'); }
    setTimeout(() => { b.textContent = was; }, 2500);
  });
})();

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
    let pts = M.jumps.flatMap(j => [M.nodes[j.a], M.nodes[j.b]]);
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
    bubble = el('circle', { class: 'bubble', r: 0 }, overG);
    for (const j of M.jumps) {
      const path = el('path', { class: 'leg' + (j.loaded ? ' is-loaded' : '') }, overG);
      const num = el('text', { class: 'leg-n' }, overG);
      num.textContent = j.n;
      legs.push({ j, path, num });
    }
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

  function curve(a, b, n) {                               // bowed to its right, so out and back don't overlap
    const dx = b[0] - a[0], dy = b[1] - a[1], len = Math.hypot(dx, dy) || 1;
    const bow = Math.min(26, len * 0.12);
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
    nextLeg = null;
    for (const L of legs) {
      L.c = curve(S(M.nodes[L.j.a]), S(M.nodes[L.j.b]));
      L.path.setAttribute('d', `M${L.c[0][0]} ${L.c[0][1]}Q${L.c[1][0]} ${L.c[1][1]} ${L.c[2][0]} ${L.c[2][1]}`);
      const mid = along(L.c, 0.5);
      L.num.setAttribute('x', mid[0]); L.num.setAttribute('y', mid[1] + 5.5);
      const done = ticks.has(L.j.n);
      if (!done && !nextLeg) nextLeg = L;
      L.path.classList.toggle('is-done', done); L.num.classList.toggle('is-done', done);
      L.path.classList.toggle('is-next', L === nextLeg);
      L.path.classList.toggle('is-focus', focus === L.j.n);
      L.num.classList.toggle('is-focus', focus === L.j.n);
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
    if (L) { L.path.classList.add('is-tour'); L.num.classList.add('is-tour'); }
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
  // Simulating: a click on a system fills the form. Courier and Items: pickup first, then the
  // drop-off, then each in turn (Items: a pickup click replaces the list; "+ Addl pickup system"
  // on the right-click menu adds to it). Bulk: each click adds a pickup line, ready for its m³.
  const simForm = () => root.querySelector('.hv-simform');
  const simKind = () => { const f = simForm(); return f ? (f.elements.kind || {}).value || '' : ''; };
  const simField = name => { const f = simForm(); if (!f) return null;
    const el = f.elements[name === 'pickups' ? 'pickups' : name]; return el && el.tagName ? el : null; };
  let fillTurn = 'frm';
  const flashField = f => { f.classList.add('is-set'); setTimeout(() => f.classList.remove('is-set'), 900); };
  function setField(name, value) {
    const f = simField(name);
    if (!f) return false;
    if (f.tagName === 'SELECT') {
      const opt = [...f.options].find(o => (o.value || o.text).toLowerCase() === value.toLowerCase());
      if (!opt) return false;
      f.value = opt.value || opt.text;
    } else f.value = value;
    flashField(f);
    fillTurn = name === 'frm' ? 'to' : 'frm';
    return true;
  }
  function addPickup(value) {
    const kind = simKind();
    if (kind === 'bulk') {
      const t = simField('pickups'); if (!t) return false;
      const lines = t.value.split('\n').map(l => l.trim()).filter(Boolean);
      if (!lines.some(l => l.split(/\s+/)[0].toLowerCase() === value.toLowerCase())) lines.push(value + ' ');
      t.value = lines.join('\n'); flashField(t);
      t.focus(); t.setSelectionRange(t.value.length, t.value.length);      // type its m³ next
      return true;
    }
    const f = simField('frm'); if (!f) return false;
    if (kind === 'items') {
      const names = f.value.split(/[,;\n]/).map(x => x.trim()).filter(Boolean);
      if (!names.some(x => x.toLowerCase() === value.toLowerCase())) names.push(value);
      f.value = names.join(', '); flashField(f); fillTurn = 'to';
      return true;
    }
    return setField('frm', value);
  }
  function fillFrom(value) {
    const kind = simKind();
    if (kind === 'bulk') return addPickup(value);
    const a = simField('frm'), b = simField('to');
    if (!a || !b) return false;
    return setField(!a.value.trim() ? 'frm' : !b.value.trim() ? 'to' : fillTurn, value);
  }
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
    if (e.button !== 0 || e.target.closest('.hv-menu')) return;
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
    tip.textContent = [[n.n, n.s.toFixed(1)].concat(tags).join(' · ')].concat(far).join('\n');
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
  box.addEventListener('contextmenu', e => {
    const [x, y] = local(e), n = nearest(x, y, 14);
    if (!n) return;
    e.preventDefault();
    tip.hidden = true;
    menu.querySelector('.hv-menu-name').textContent = n.n;
    menu.dataset.id = n.id;
    const kind = simKind();
    menu.querySelector('[data-act="from"]').hidden = !kind || kind === 'old';
    menu.querySelector('[data-act="to"]').hidden = !(kind === 'courier' || kind === 'items' || kind === 'bulk');
    menu.querySelector('[data-act="addpick"]').hidden = kind !== 'items';
    menu.dataset.name = n.n;
    const jamBtn = menu.querySelector('[data-act="jam"]');
    jamBtn.textContent = 'Mark jammed'; jamBtn.classList.remove('is-ask');
    menu.querySelector('[data-act="jam"]').hidden = has(n, 'j') || has(n, 'i');
    menu.querySelector('[data-act="clear"]').hidden = !has(n, 'j');
    menu.querySelector('[data-act="avoid"]').hidden = !(M.jumps.length) || state.avoid.includes(String(n.id));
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
    menu.hidden = true;
    const id = menu.dataset.id;
    if (b.dataset.act === 'addpick') return void addPickup(menu.dataset.name);
    if (b.dataset.act === 'from') {
      if (simKind() === 'items') { const f = simField('frm'); if (f) { f.value = menu.dataset.name; flashField(f); fillTurn = 'to'; } return; }
      return void (simKind() === 'bulk' ? addPickup(menu.dataset.name) : setField('frm', menu.dataset.name));
    }
    if (b.dataset.act === 'to') return void setField('to', menu.dataset.name);
    if (b.dataset.act === 'avoid') { state.avoid.push(id); return reload(); }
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
    try { await navigator.clipboard.writeText(text); }
    catch (_) {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); } catch (__) { /* nothing more to try */ }
      ta.remove();
    }
    const old = btn.textContent; btn.textContent = 'Copied'; setTimeout(() => { btn.textContent = old; }, 1200);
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
    if ((b = pick('[data-layer]'))) { layers[b.dataset.layer] = !layers[b.dataset.layer]; mem.set('hv:layers', layers); applyLayers(); place(); return; }
    if ((b = pick('[data-hulls]'))) { state.hulls = b.dataset.hulls; return reload(); }
    if ((b = pick('[data-unavoid]'))) { state.avoid = state.avoid.filter(a => a !== b.dataset.unavoid); return reload(); }
    if ((b = pick('[data-copy]'))) return copy(b.dataset.copy, b);
    if ((b = pick('[data-card]'))) return openCard(b.dataset.card);
    if (pick('[data-fuel]')) return openCard('fuel');
    if (pick('[data-close]')) { drawer.hidden = true; return; }
    if (pick('.hv-tickbox, form, button, a, summary, select, input')) return;
    if ((b = pick('.hv-step'))) setFocus(Number(b.dataset.step), false);
  });
  root.addEventListener('submit', e => {                  // "Mark jammed" on a step asks once
    const f = e.target.closest('form[data-confirm]');
    if (!f || f.dataset.asked) return;
    e.preventDefault();
    f.dataset.asked = '1';
    const b = f.querySelector('button');
    const old = b.textContent; b.textContent = f.dataset.confirm; b.classList.add('is-ask');
    setTimeout(() => { delete f.dataset.asked; b.textContent = old; b.classList.remove('is-ask'); }, 4000);
  });
  root.addEventListener('mouseover', e => {
    const li = e.target.closest('.hv-step.hv-jump');
    const n = li ? Number(li.dataset.step) : null;
    if (focus !== null) return;                           // a picked step holds the stage
    for (const L of legs) L.path.classList.toggle('is-focus', L.j.n === n);
  });
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if (drawer.hidden && menu.hidden && focus !== null) setFocus(focus, false);      // back to the whole plan
    drawer.hidden = true; menu.hidden = true;
  });
  document.addEventListener('pointerdown', e => {          // a click anywhere outside the drawer closes it
    if (!drawer.hidden && !e.target.closest('#hv-drawer, [data-card], [data-fuel]')) drawer.hidden = true;
  });
  document.addEventListener('pointerdown', e => { if (!menu.hidden && !e.target.closest('.hv-menu')) menu.hidden = true; });

  initRun();
  // pilot positions, fatigue and incursions refresh behind the page; the next load shows them
  if (mode !== 'jump') fetch('/hauling-v2/live', { headers: { 'X-Requested-With': 'fetch' } }).catch(() => {});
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

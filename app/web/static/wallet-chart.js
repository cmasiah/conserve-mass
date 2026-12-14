// Wallet balance chart: total / personal / corp lines with a Y axis in ISK and dates along the
// bottom, daily ISK in and out as faint bars, and a hover line that shows the day's balances
// and what moved them (biggest areas first). Data: <script id="wl-data" type="application/json">.
// Redrawn when the period or scope buttons swap the page in place (the cmass:live event).
(() => {
  let box, pts = [];
  const NS = 'http://www.w3.org/2000/svg';
  const isk = (v) => { const a = Math.abs(v), s = v < 0 ? '−' : '';
    return s + (a >= 1e12 ? (a / 1e12).toFixed(2) + 'T' : a >= 1e9 ? (a / 1e9).toFixed(2) + 'B' : a >= 1e6 ? (a / 1e6).toFixed(1) + 'M'
      : a >= 1e3 ? (a / 1e3).toFixed(0) + 'K' : a.toFixed(0)); };
  const el = (tag, attrs, parent) => { const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]); if (parent) parent.append(e); return e; };
  const nice = (lo, hi, n) => {                      // round axis steps: 1, 2, 2.5, 5 × 10^k
    const raw = (hi - lo) / n || 1, mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(s => s >= raw);
    return { lo: Math.floor(lo / step) * step, hi: Math.ceil(hi / step) * step, step };
  };
  // A smooth line through every point that never overshoots it (monotone cubic, Fritsch-Carlson):
  // a curve can't dip below a real low or rise above a real high between two days.
  const smooth = (xy) => {
    const n = xy.length;
    if (n < 3) return 'M' + xy.map(p => p.join(',')).join('L');
    const d = [], m = [];
    for (let i = 0; i < n - 1; i++) d.push((xy[i + 1][1] - xy[i][1]) / (xy[i + 1][0] - xy[i][0]));
    m.push(d[0]);
    for (let i = 1; i < n - 1; i++) m.push(d[i - 1] * d[i] <= 0 ? 0 : (d[i - 1] + d[i]) / 2);
    m.push(d[n - 2]);
    for (let i = 0; i < n - 1; i++) {
      if (d[i] === 0) { m[i] = 0; m[i + 1] = 0; continue; }
      const a = m[i] / d[i], b = m[i + 1] / d[i], h = a * a + b * b;
      if (h > 9) { const t = 3 / Math.sqrt(h); m[i] = t * a * d[i]; m[i + 1] = t * b * d[i]; }
    }
    let out = `M${xy[0][0]},${xy[0][1]}`;
    for (let i = 0; i < n - 1; i++) {
      const [x0, y0] = xy[i], [x1, y1] = xy[i + 1], dx = (x1 - x0) / 3;
      out += `C${x0 + dx},${y0 + m[i] * dx} ${x1 - dx},${y1 - m[i + 1] * dx} ${x1},${y1}`;
    }
    return out;
  };
  function draw() {
    box = document.getElementById('wl-plot');
    const src = document.getElementById('wl-data');
    if (!box || !src) return;
    try { pts = JSON.parse(src.textContent); } catch (_) { return; }
    if (pts.length < 2) return;
    box.querySelectorAll('svg, .wl-tip').forEach(n => n.remove());
    const W = Math.max(320, box.clientWidth), H = 300, L = 64, R = 12, T = 10, B = 26, BAR = 46;
    const keys = ['t', 'p', 'c'];
    const lo0 = Math.min(...pts.flatMap(p => keys.map(k => p[k]))), hi0 = Math.max(...pts.flatMap(p => keys.map(k => p[k])));
    const ax = nice(lo0, hi0 === lo0 ? lo0 + 1 : hi0, 4);
    const plotH = H - T - B - BAR, x = i => L + (W - L - R) * i / (pts.length - 1);
    const y = v => T + plotH * (1 - (v - ax.lo) / (ax.hi - ax.lo));
    const svg = el('svg', { viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: 'wl-svg' }, box);
    for (let v = ax.lo; v <= ax.hi + ax.step / 2; v += ax.step) {        // Y axis: gridlines + ISK
      el('line', { x1: L, x2: W - R, y1: y(v), y2: y(v), class: 'g' }, svg);
      el('text', { x: L - 8, y: y(v) + 4, class: 'yl' }, svg).textContent = isk(v);
    }
    const every = Math.max(1, Math.ceil(pts.length / 8));                // dates along the bottom
    pts.forEach((p, i) => {                                               // the last date only if it has room
      const last = i === pts.length - 1, room = last && (i % every) >= every * .6;
      if (i % every === 0 && !(i > 0 && pts.length - 1 - i < every * .6 && !last) || room)
        el('text', { x: x(i), y: H - 6, class: 'xl' }, svg).textContent = p.d.slice(5); });
    const flowMax = Math.max(1, ...pts.map(p => Math.max(p.in, p.out)));  // daily in/out bars
    const base = T + plotH + BAR / 2 + 6, bw = Math.max(2, (W - L - R) / pts.length * .5);
    el('line', { x1: L, x2: W - R, y1: base, y2: base, class: 'g' }, svg);
    pts.forEach((p, i) => {
      if (p.in) el('rect', { x: x(i) - bw / 2, y: base - (BAR / 2) * p.in / flowMax, width: bw, height: (BAR / 2) * p.in / flowMax, class: 'bin' }, svg);
      if (p.out) el('rect', { x: x(i) - bw / 2, y: base, width: bw, height: (BAR / 2) * p.out / flowMax, class: 'bout' }, svg);
    });
    const line = k => smooth(pts.map((p, i) => [x(i), y(p[k])]));
    el('path', { d: line('t') + `L${x(pts.length - 1)},${y(ax.lo)}L${x(0)},${y(ax.lo)}Z`, class: 'fill' }, svg);
    [['c', 'corp'], ['p', 'personal'], ['t', 'total']].forEach(([k, cls]) => el('path', { d: line(k), class: 'ln ' + cls }, svg));
    const cross = el('line', { y1: T, y2: H - B, class: 'cross', visibility: 'hidden' }, svg);
    const dots = keys.map(k => el('circle', { r: 3.5, class: 'dot dot-' + k, visibility: 'hidden' }, svg));
    const tip = document.createElement('div'); tip.className = 'wl-tip'; tip.hidden = true; box.append(tip);
    const show = (i) => {
      const p = pts[i], prev = pts[i - 1], dx = x(i);
      cross.setAttribute('x1', dx); cross.setAttribute('x2', dx); cross.setAttribute('visibility', 'visible');
      keys.forEach((k, j) => { dots[j].setAttribute('cx', dx); dots[j].setAttribute('cy', y(p[k])); dots[j].setAttribute('visibility', 'visible'); });
      const ch = prev ? p.t - prev.t : 0;
      tip.innerHTML = `<b>${p.d}</b>` +
        `<div class="r"><span><i class="k-total"></i>Total</span><span>${isk(p.t)}</span></div>` +
        `<div class="r"><span><i class="k-personal"></i>Personal</span><span>${isk(p.p)}</span></div>` +
        `<div class="r"><span><i class="k-corp"></i>Corp</span><span>${isk(p.c)}</span></div>` +
        (prev ? `<div class="r chg ${ch >= 0 ? 'pos' : 'neg'}"><span>Change</span><span>${ch >= 0 ? '+' : ''}${isk(ch)}</span></div>` : '') +
        (p.in || p.out ? `<div class="r sub"><span>In · out</span><span>${isk(p.in)} · ${isk(p.out)}</span></div>` : '') +
        p.a.map(([a, v]) => `<div class="r sub"><span>${a}</span><span class="${v >= 0 ? 'pos' : 'neg'}">${v >= 0 ? '+' : ''}${isk(v)}</span></div>`).join('');
      tip.hidden = false;
      const tw = tip.offsetWidth, left = dx + 14 + tw > W ? dx - tw - 14 : dx + 14;
      tip.style.left = left + 'px'; tip.style.top = T + 'px';
    };
    const hide = () => { tip.hidden = true; cross.setAttribute('visibility', 'hidden'); dots.forEach(d => d.setAttribute('visibility', 'hidden')); };
    svg.addEventListener('mousemove', (e) => {
      const r = svg.getBoundingClientRect(), mx = (e.clientX - r.left) * (W / r.width);
      show(Math.max(0, Math.min(pts.length - 1, Math.round((mx - L) / (W - L - R) * (pts.length - 1)))));
    });
    svg.addEventListener('mouseleave', hide);
  }
  draw();
  document.addEventListener('cmass:live', draw);
  let t; window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(draw, 150); });
})();

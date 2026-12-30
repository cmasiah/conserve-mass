// Getting started: a short tour for someone's first visit to a page of the Orchard. ONE engine
// for every page: the page says what to show in <script type="application/json" id="or-tour-data">
// {"tour": name, "auto": first visit?, "csrf": token, "steps": [{"at": [selectors], "title", "text"}]}.
// Each step lights up the things its selectors find ("a >> b" lights everything from a to b
// as one) and says what they are for. A step can open something first: {"open": selector to
// click, "shown": what must be visible, "close": selector to click when the step is left}.
// "place": "top" puts the card near the top of the screen whatever is lit; "right" puts it
// to the right of what is lit. "show": selectors of things to make visible for the step
// (buttons that only appear on hover); "selector => class" gives it that class instead, for
// a part with its own way of staying out (the drawer's tabs). In text, {out|Word} {low|Word} {warn|Word} {attn|Word}
// colour a word like the stock tag of that level.
// "arrows": true draws a curved arrow from the card to each lit thing ([0] = only the first).
// In a step's text, __words__ are underlined and a line break starts a new line. Skip (the button, Esc, or a click on the dimmed page)
// ends it; finishing or skipping is remembered with the member's account, per tour, so each
// shows once per person. "Getting started" in the top bar plays it again.
(() => {
  // The ? in the top bar shows its full "Getting started" label for the first 5 seconds of every
  // page load, then folds back to the icon (hover or focus still opens it).
  const help = document.getElementById('or-tour-open');
  if (help) { help.classList.add('is-open'); setTimeout(() => help.classList.remove('is-open'), 5000); }
  const src = document.getElementById('or-tour-data');
  if (!src) return;
  let cfg;
  try { cfg = JSON.parse(src.textContent); } catch (e) { return; }
  const STEPS = cfg.steps || [];
  if (!STEPS.length) return;
  let layer = null, at = 0, told = false, opened = null, shown = [];   // shown: [element, class]
  const svgNS = 'http://www.w3.org/2000/svg';

  // Whatever the step opened (the cart) is closed again when the tour moves on or ends.
  function shut() {
    shown.forEach(([el, cls]) => el.classList.remove(cls));
    shown = [];
    if (!opened) return;
    const b = document.querySelector(opened);
    opened = null;
    if (b) b.click();
  }
  function done() {
    if (!layer) return;
    shut();
    layer.remove(); layer = null;
    removeEventListener('resize', place); removeEventListener('scroll', place, true);
    document.removeEventListener('keydown', onKey, true);
    if (told) return;
    told = true;
    fetch('/tour/done', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                          body: JSON.stringify({ csrf: cfg.csrf, tour: cfg.tour }) }).catch(() => {});
  }
  function onKey(e) {
    if (e.key === 'Escape') { e.stopPropagation(); done(); }
    else if (e.key === 'Enter' || e.key === 'ArrowRight') { e.preventDefault(); go(at + 1); }
    else if (e.key === 'ArrowLeft' && at > 0) go(at - 1);
  }
  const seen = el => el && el.getClientRects().length;
  // One rect per selector; "a >> b" is one rect around both ends.
  function rects() {
    return STEPS[at].at.map(s => {
      const els = s.split('>>').map(x => document.querySelector(x.trim())).filter(seen);
      if (!els.length) return null;
      const rs = els.map(el => el.getBoundingClientRect());
      return { left: Math.min(...rs.map(r => r.left)), top: Math.min(...rs.map(r => r.top)),
               right: Math.max(...rs.map(r => r.right)), bottom: Math.max(...rs.map(r => r.bottom)), el: els[0] };
    }).filter(Boolean);
  }

  function place() {
    if (!layer) return;
    const W = innerWidth, H = innerHeight, pad = 6;
    const boxes = rects().map(r => {
      const x = Math.max(4, r.left - pad), y = Math.max(4, r.top - pad);
      return { x, y, w: Math.min(W - 4, r.right + pad) - x, h: Math.min(H - 4, r.bottom + pad) - y };
    }).filter(b => b.w > 0 && b.h > 0);
    const svg = layer.querySelector('svg');
    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    const mask = svg.querySelector('mask');
    mask.querySelectorAll('.hole').forEach(n => n.remove());
    layer.querySelectorAll('.or-tour-ring').forEach(n => n.remove());
    boxes.forEach(b => {
      const hole = document.createElementNS(svgNS, 'rect');
      hole.setAttribute('class', 'hole'); hole.setAttribute('fill', '#000');
      [['x', b.x], ['y', b.y], ['width', b.w], ['height', b.h], ['rx', 3]].forEach(([k, v]) => hole.setAttribute(k, v));
      mask.appendChild(hole);
      const ring = document.createElement('i');
      ring.className = 'or-tour-ring';
      ring.style.cssText = `left:${b.x}px;top:${b.y}px;width:${b.w}px;height:${b.h}px`;
      layer.appendChild(ring);
    });
    // The card: under everything that is lit, above it when there's no room. When the lit area
    // is tall (the whole table) or the screen is narrow it goes above the lit area, or just inside its top.
    // A step with arrows keeps its distance so the arrows have room to curve.
    const card = layer.querySelector('.or-tour-card');
    card.style.left = card.style.top = card.style.bottom = '';
    svg.querySelectorAll('.or-tour-arrow').forEach(n => n.remove());
    const cw = card.offsetWidth, ch = card.offsetHeight;
    const y0 = Math.min(...boxes.map(b => b.y)), y1 = Math.max(...boxes.map(b => b.y + b.h));
    const x0 = Math.min(...boxes.map(b => b.x)), x1 = Math.max(...boxes.map(b => b.x + b.w));
    const want = STEPS[at].arrows, gap = want ? 64 : 12;
    let cx, cy;
    if (!boxes.length || W < 640 || STEPS[at].place === 'top' || y1 - y0 > H * 0.5) { cx = Math.max(8, (W - cw) / 2);
      // Above the lit area when it fits there, otherwise well inside it (clear of its header row),
      // never straddling its edge, where half the card would sit on the dimmed page.
      cy = !boxes.length ? Math.min(96, H - ch - 8) : y0 - ch - gap >= 8 ? y0 - ch - gap : Math.min(H - ch - 8, Math.max(8, y0) + 64); }
    else if (STEPS[at].place === 'right') {
      cx = Math.min(W - cw - 8, x1 + (want ? 200 : 16)); cy = Math.max(8, Math.min(H - ch - 8, (y0 + y1) / 2 - ch / 2));
    } else {
      cy = y1 + gap + ch < H - 8 ? y1 + gap : Math.max(8, y0 - ch - gap);
      cx = Math.max(8, Math.min(W - cw - 8, (x0 + x1) / 2 - cw / 2 - (want ? 90 : 0)));
    }
    card.style.top = cy + 'px'; card.style.left = cx + 'px';
    if (!want || W < 640) return;
    const to = want === true ? boxes : boxes.filter((_, i) => want.includes(i));
    to.forEach((b, i) => {
      const tx = b.x + b.w / 2, ty = b.y + b.h / 2;
      // leave the card from the edge that faces the thing, at the point nearest to it,
      // and arrive at the middle of the thing's facing edge
      const sx = Math.max(cx + 24, Math.min(cx + cw - 24, tx));
      const sy = ty < cy ? cy : ty > cy + ch ? cy + ch : cy + ch / 2;
      const beside = sy > cy && sy < cy + ch;             // the thing is level with the card: come in from the side
      let ex = beside ? (tx < cx ? b.x + b.w : b.x) : tx, ey = beside ? ty : (ty < cy ? b.y + b.h : b.y);
      if (ex === sx && ey === sy) return;
      const dx = ex - sx, dy = ey - sy, len = Math.hypot(dx, dy) || 1;
      ex -= dx / len * 5; ey -= dy / len * 5;
      const bend = (i % 2 ? -1 : 1) * Math.min(60, len * 0.28);
      const mx = (sx + ex) / 2 - dy / len * bend, my = (sy + ey) / 2 + dx / len * bend;
      const path = document.createElementNS(svgNS, 'path');
      path.setAttribute('class', 'or-tour-arrow');
      path.setAttribute('d', `M${sx} ${sy} Q${mx} ${my} ${ex} ${ey}`);
      path.setAttribute('marker-end', 'url(#or-tour-head)');
      svg.appendChild(path);
    });
  }

  // A step's text: escaped, then __words__ underlined and line breaks kept.
  function rich(text) {
    const esc = String(text).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
    return esc.replace(/\{(out|low|warn|attn)\|(.+?)\}/g, '<b class="or-tour-t t-$1">$2</b>').replace(/__(.+?)__/g, '<u>$1</u>').replace(/\n/g, '<br>');
  }

  function go(n) {
    if (n >= STEPS.length) return done();
    shut();
    at = Math.max(0, n);
    const s = STEPS[at], card = layer.querySelector('.or-tour-card');
    if (s.open && !seen(document.querySelector(s.shown))) {
      const b = document.querySelector(s.open);
      if (b) { b.click(); opened = s.close || null; setTimeout(place, 60); setTimeout(place, 400); }   // again once it has slid in
    }
    (s.show || []).forEach(q => {
      const [sel, cls] = q.split('=>').map(x => x.trim()), el = document.querySelector(sel);
      if (el) { el.classList.add(cls || 'or-tour-show'); shown.push([el, cls || 'or-tour-show']); }
    });
    if ((s.show || []).length) { setTimeout(place, 120); setTimeout(place, 450); }      // again once it has slid out
    card.querySelector('h3').textContent = s.title;
    card.querySelector('p').innerHTML = rich(s.text);
    card.querySelector('.or-tour-prev').hidden = at === 0;
    card.querySelector('.or-tour-n').textContent = (at + 1) + ' of ' + STEPS.length;
    card.querySelector('.or-tour-next').textContent = at === STEPS.length - 1 ? 'Done' : 'Next';
    const first = rects()[0];
    if (first && at > 0) first.el.scrollIntoView({ block: 'center', inline: 'nearest' });
    place();
    card.querySelector('.or-tour-next').focus();
  }

  function start() {
    if (layer) return;
    layer = document.createElement('div');
    layer.className = 'or-tour';
    layer.innerHTML = '<svg aria-hidden="true" preserveAspectRatio="none"><defs><mask id="or-tour-mask"><rect width="100%" height="100%" fill="#fff"/></mask>' +
      '<marker id="or-tour-head" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M1 1L9 5L1 9" fill="none" stroke="#6fb4be" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></marker></defs>' +
      '<rect class="or-tour-dim" width="100%" height="100%" mask="url(#or-tour-mask)"/></svg>' +
      '<section class="or-tour-card" role="dialog" aria-modal="true" aria-label="Getting started"><small class="or-tour-n"></small><h3></h3><p></p>' +
      '<footer><button type="button" class="or-tour-btn or-tour-skip">Skip</button><span class="or-tour-nav"><button type="button" class="or-tour-btn or-tour-prev">Previous</button><button type="button" class="or-tour-btn go or-tour-next">Next</button></span></footer></section>';
    document.body.appendChild(layer);
    layer.querySelector('.or-tour-skip').addEventListener('click', done);
    layer.querySelector('.or-tour-next').addEventListener('click', () => go(at + 1));
    layer.querySelector('.or-tour-prev').addEventListener('click', () => go(at - 1));
    layer.querySelector('svg').addEventListener('click', done);
    addEventListener('resize', place); addEventListener('scroll', place, true);
    document.addEventListener('keydown', onKey, true);
    go(0);
  }

  const again = document.getElementById('or-tour-open');
  if (again) again.addEventListener('click', () => { told = true; start(); });      // a replay changes nothing on the server
  // First visit: the tour starts by itself. With the monthly copying reminder open over the
  // page it waits, and starts once that is acknowledged, so the two never show at once.
  if (cfg.auto) {
    const rem = document.getElementById('or-reminder');
    if (rem) rem.addEventListener('close', () => setTimeout(start, 400), { once: true });
    else setTimeout(start, 500);
  }
})();

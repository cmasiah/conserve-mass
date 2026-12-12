// Getting started: a short tour for someone's first visit to a page of the Orchard. ONE engine
// for every page: the page says what to show in <script type="application/json" id="or-tour-data">
// {"tour": name, "auto": first visit?, "csrf": token, "steps": [{"at": [selectors], "title", "text"}]}.
// Each step lights up the things its selectors find ("a >> b" lights everything from a to b
// as one) and says what they are for. A step can open something first: {"open": selector to
// click, "shown": what must be visible, "close": selector to click when the step is left}. Skip (the button, Esc, or a click on the dimmed page)
// ends it; finishing or skipping is remembered with the member's account, per tour, so each
// shows once per person. "Getting started" in the top bar plays it again.
(() => {
  const src = document.getElementById('or-tour-data');
  if (!src) return;
  let cfg;
  try { cfg = JSON.parse(src.textContent); } catch (e) { return; }
  const STEPS = cfg.steps || [];
  if (!STEPS.length) return;
  let layer = null, at = 0, told = false, opened = null;
  const svgNS = 'http://www.w3.org/2000/svg';

  // Whatever the step opened (the cart) is closed again when the tour moves on or ends.
  function shut() {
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
    // The card: under everything that is lit, above it when there's no room, at the bottom of
    // the screen when the lit area is tall (the whole table) or the screen is narrow. Never on top.
    const card = layer.querySelector('.or-tour-card');
    card.style.left = card.style.top = card.style.bottom = '';
    const cw = card.offsetWidth, ch = card.offsetHeight;
    const y0 = Math.min(...boxes.map(b => b.y)), y1 = Math.max(...boxes.map(b => b.y + b.h));
    const x0 = Math.min(...boxes.map(b => b.x)), x1 = Math.max(...boxes.map(b => b.x + b.w));
    if (!boxes.length || W < 640 || y1 - y0 > H * 0.5) { card.style.left = Math.max(8, (W - cw) / 2) + 'px'; card.style.bottom = '18px'; return; }
    card.style.top = (y1 + 12 + ch < H - 8 ? y1 + 12 : Math.max(8, y0 - ch - 12)) + 'px';
    card.style.left = Math.max(8, Math.min(W - cw - 8, (x0 + x1) / 2 - cw / 2)) + 'px';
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
    card.querySelector('h3').textContent = s.title;
    card.querySelector('p').textContent = s.text;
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
    layer.innerHTML = '<svg aria-hidden="true" preserveAspectRatio="none"><defs><mask id="or-tour-mask"><rect width="100%" height="100%" fill="#fff"/></mask></defs>' +
      '<rect class="or-tour-dim" width="100%" height="100%" mask="url(#or-tour-mask)"/></svg>' +
      '<section class="or-tour-card" role="dialog" aria-modal="true" aria-label="Getting started"><small class="or-tour-n"></small><h3></h3><p></p>' +
      '<footer><button type="button" class="or-tour-btn or-tour-skip">Skip</button><button type="button" class="or-tour-btn go or-tour-next">Next</button></footer></section>';
    document.body.appendChild(layer);
    layer.querySelector('.or-tour-skip').addEventListener('click', done);
    layer.querySelector('.or-tour-next').addEventListener('click', () => go(at + 1));
    layer.querySelector('svg').addEventListener('click', done);
    addEventListener('resize', place); addEventListener('scroll', place, true);
    document.addEventListener('keydown', onKey, true);
    go(0);
  }

  const again = document.getElementById('or-tour-open');
  if (again) again.addEventListener('click', () => { told = true; start(); });      // a replay changes nothing on the server
  if (cfg.auto) setTimeout(start, 500);
})();

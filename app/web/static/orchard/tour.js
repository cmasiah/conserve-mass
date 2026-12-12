// Getting started: a short tour of the catalog for a member's first visit. Each step lights up
// one or two things on the page and says what they are for. Skip (the button, Esc, or a click
// on the dimmed page) ends it; finishing or skipping is remembered with the member's account,
// so it shows once per person. "Getting started" in the top bar plays it again.
(() => {
  const shop = document.getElementById('or-shop');
  if (!shop) return;
  const stock = shop.dataset.stock === '1';
  const STEPS = [
    { at: ['#or-list'], title: 'Browse the catalog',
      text: 'Everything the corp has available for you' + (stock ? ', and the amount in stock.' : '.') },
    { at: ['#or-q', '.or-only'], title: 'Find it fast',
      text: 'Search by name. Tick Available only to hide what can’t be ordered right now.' },
    { at: ['#or-bulk-open'], title: 'Got a list?',
      text: 'Bulk request: paste names and runs, and the cart fills itself.' },
    { at: ['.or-th-runs .or-switch', '#or-list tbody tr:not([hidden]) .or-runs'], title: 'Max Run, or your own number',
      text: 'On: every blueprint is set to a full copy. Off: type the runs you want on each row.' },
    { at: ['#or-list tbody tr:not([hidden]) .or-add', '#or-cart-open'], title: 'Add, then order',
      text: 'Add what you need, open the cart, and press Order now.' },
  ];
  let layer = null, at = 0, told = false;
  const svgNS = 'http://www.w3.org/2000/svg';

  function done() {
    if (!layer) return;
    layer.remove(); layer = null;
    removeEventListener('resize', place); removeEventListener('scroll', place, true);
    document.removeEventListener('keydown', onKey, true);
    if (told) return;
    told = true;
    fetch('/tour/done', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                          body: JSON.stringify({ csrf: shop.dataset.csrf }) }).catch(() => {});
  }
  function onKey(e) {
    if (e.key === 'Escape') { e.stopPropagation(); done(); }
    else if (e.key === 'Enter' || e.key === 'ArrowRight') { e.preventDefault(); go(at + 1); }
    else if (e.key === 'ArrowLeft' && at > 0) go(at - 1);
  }
  const targets = () => STEPS[at].at.map(s => document.querySelector(s)).filter(el => el && el.getClientRects().length);

  function place() {
    if (!layer) return;
    const W = innerWidth, H = innerHeight, pad = 6;
    const boxes = targets().map(el => {
      const r = el.getBoundingClientRect();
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
    at = Math.max(0, n);
    const s = STEPS[at], card = layer.querySelector('.or-tour-card');
    card.querySelector('h3').textContent = s.title;
    card.querySelector('p').textContent = s.text;
    card.querySelector('.or-tour-n').textContent = (at + 1) + ' of ' + STEPS.length;
    card.querySelector('.or-tour-next').textContent = at === STEPS.length - 1 ? 'Done' : 'Next';
    const first = targets()[0];
    if (first && at > 0) first.scrollIntoView({ block: 'center', inline: 'nearest' });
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
      '<footer><button type="button" class="or-btn or-quiet or-tour-skip">Skip</button><button type="button" class="or-btn or-go or-tour-next">Next</button></footer></section>';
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
  if (shop.dataset.tour === '1') setTimeout(start, 500);
})();

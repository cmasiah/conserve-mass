/* The Orchard shop: filters, the runs boxes (always rounded up to whole copies), the cart
   drawer (kept in this browser until ordered) and bulk requests. */
(() => {
  const shop = document.getElementById('or-shop'); if (!shop) return;
  const $ = id => document.getElementById(id);
  const csrf = shop.dataset.csrf, KEY = 'orchard.cart.' + shop.dataset.me, TO_KEY = 'orchard.to.' + shop.dataset.me;
  // "Contract to": kept in this browser only (never a cookie, never on the server until an order carries it)
  const toBox = $('or-to');
  try { toBox.value = localStorage.getItem(TO_KEY) || ''; } catch (_) { /* private mode */ }
  toBox.addEventListener('change', () => { try { const v = toBox.value.trim(); v ? localStorage.setItem(TO_KEY, v) : localStorage.removeItem(TO_KEY); } catch (_) {} });
  const rows = [...document.querySelectorAll('#or-list tbody tr')];
  const byId = new Map(rows.map(r => [r.dataset.id, r]));
  const fmt = n => Number(n).toLocaleString('en-US');
  // Max Run (per character, off by default): on, the boxes round up to whole copies and step a copy
  // at a time; off, people ask for exactly the runs they want (17, 22, 125) and the order says so.
  let maxRun = false;
  // full: an item sold in single runs up to a whole copy, Max Run or not: 1, 2 ... 40 by ones, then
  // whole full-size copies (80, 120). Its copies: whole ones first, the rest 1-run copies.
  const roundUp = (n, step, exact, full) => {
    n = Math.max(1, Math.min(parseInt(String(n).replace(/[^\d]/g, ''), 10) || 1, 100000));
    if (!maxRun) return n;
    if (full) return n <= full ? n : Math.ceil(n / full) * full;
    return (exact && n < exact) ? n : Math.ceil(n / step) * step;
  };
  const copies = (runs, step, exact, full) => (exact && runs < exact) ? 1
    : full ? Math.max(1, Math.floor(runs / full) + Math.ceil((runs % full) / step))
    : Math.max(1, Math.ceil(runs / step));   // stock is in copies
  const meta = r => ({ step: +r.dataset.step || 1, exact: +r.dataset.exact || 0, full: +r.dataset.full || 0 });

  // ---- runs boxes: arrows and the wheel move one copy at a time; typing rounds up when you leave the box
  function setRuns(input, r, n) {
    const m = meta(r), v = roundUp(n, m.step, m.exact, m.full);
    if (String(v) !== input.value.replace(/,/g, '')) { input.classList.remove('rounded'); void input.offsetWidth; input.classList.add('rounded'); }
    input.value = v;
    const note = input.closest('td, li') && input.closest('td, li').querySelector('.or-bpc');
    if (note) note.textContent = m.full ? (v % m.full === 0 ? v / m.full + ' BPC · ' + m.full + ' runs each' : copies(v, m.step, m.exact, m.full) + ' BPC')
                                 : maxRun || m.step <= 1 ? copies(v, m.step, m.exact) + ' BPC' + (m.step > 1 ? ' · ' + m.step + ' runs each' : '')
                                                       : v + ' run' + (v === 1 ? '' : 's') + ' asked · copies hold ' + m.step;
    return v;
  }
  function nudge(input, r, dir) {
    const m = meta(r), cur = parseInt(input.value.replace(/[^\d]/g, ''), 10) || 0;
    if (!maxRun) return setRuns(input, r, Math.max(1, cur + dir));
    if (m.full) return setRuns(input, r, dir > 0 ? (cur < m.full ? cur + 1 : Math.floor(cur / m.full) * m.full + m.full)
                                                 : (cur <= m.full ? cur - 1 : Math.ceil(cur / m.full) * m.full - m.full));
    let v;
    if (dir > 0) v = (m.exact && cur < m.exact - 1) ? cur + 1 : (m.exact && cur < m.exact) ? m.step : Math.floor(cur / m.step) * m.step + m.step;
    else if (m.exact && cur <= m.step) v = cur >= m.exact ? m.exact - 1 : cur - 1;       // under a copy: one at a time
    else v = Math.max(m.step, Math.ceil(cur / m.step) * m.step - m.step);
    return setRuns(input, r, Math.max(1, v));
  }
  rows.forEach(r => {
    const input = r.querySelector('.or-runs input'); if (!input) return;
    input.addEventListener('change', () => setRuns(input, r, input.value));
    input.addEventListener('wheel', e => { if (document.activeElement !== input) return; e.preventDefault(); nudge(input, r, e.deltaY < 0 ? 1 : -1); }, { passive: false });
    input.addEventListener('keydown', e => { if (e.key === 'ArrowUp' || e.key === 'ArrowDown') { e.preventDefault(); nudge(input, r, e.key === 'ArrowUp' ? 1 : -1); } if (e.key === 'Enter') { setRuns(input, r, input.value); add(r.dataset.id, +input.value); } });
    r.querySelector('.up').addEventListener('click', () => nudge(input, r, 1));
    r.querySelector('.dn').addEventListener('click', () => nudge(input, r, -1));
    r.querySelector('.or-add').addEventListener('click', () => add(r.dataset.id, setRuns(input, r, input.value)));
  });

  // ---- filters, search, sort
  // What you chose last time (Available only, the category, the sort): kept in this browser, per character.
  const PREF_KEY = 'orchard.view.' + shop.dataset.me;
  let prefs = {};
  try { prefs = JSON.parse(localStorage.getItem(PREF_KEY) || '{}') || {}; } catch (_) { prefs = {}; }
  const keep = (k, v) => { prefs[k] = v; try { localStorage.setItem(PREF_KEY, JSON.stringify(prefs)); } catch (_) {} };
  let preset = '';
  const q = $('or-q'), avail = $('or-avail'), maxBox = $('or-max');
  avail.checked = !!prefs.avail;
  function setMax(on) {
    maxRun = !!on; maxBox.checked = maxRun;
    rows.forEach(r => { const i = r.querySelector('.or-runs input'); if (i) setRuns(i, r, maxRun && !meta(r).full ? meta(r).step : 1); });
  }
  setMax(prefs.max);
  maxBox.addEventListener('change', () => { keep('max', maxBox.checked); setMax(maxBox.checked); paint(); });
  const chip = [...document.querySelectorAll('.or-chip')].find(c => c.dataset.preset === prefs.preset);
  if (chip && prefs.preset) { document.querySelectorAll('.or-chip').forEach(x => x.classList.toggle('on', x === chip)); preset = prefs.preset; }
  function filter() {
    const words = q.value.toLowerCase().split(/\s+/).filter(Boolean);
    let shown = 0;
    rows.forEach(r => {
      const hay = (r.dataset.name + ' ' + r.dataset.cat).toLowerCase();
      const ok = (!preset || r.dataset.preset === preset) && (!avail.checked || r.dataset.ok === '1') && words.every(w => hay.includes(w));
      r.hidden = !ok; if (ok) shown++;
    });
    $('or-none').hidden = shown > 0;
  }
  document.querySelectorAll('.or-chip').forEach(c => c.addEventListener('click', () => {
    preset = c.dataset.preset === preset ? '' : c.dataset.preset;           // the chosen one again: back to All
    document.querySelectorAll('.or-chip').forEach(x => x.classList.toggle('on', x.dataset.preset === preset));
    keep('preset', preset); filter();
  }));
  q.addEventListener('input', filter); avail.addEventListener('change', () => { keep('avail', avail.checked); filter(); });
  const keyOf = { name: r => r.dataset.name.toLowerCase(), cat: r => r.dataset.cat.toLowerCase() + r.dataset.name.toLowerCase(), st: r => -r.dataset.ok, stock: r => -r.dataset.stock };
  // Sorting keeps what is unavailable at the end, whichever column and direction.
  function sortBy(th, dir) {
    const k = keyOf[th.dataset.sort];
    document.querySelectorAll('#or-list th').forEach(x => x.classList.remove('sorted', 'desc'));
    th.classList.add('sorted'); th.classList.toggle('desc', dir < 0);
    const body = document.querySelector('#or-list tbody');
    [...rows].sort((a, b) => (b.dataset.ok - a.dataset.ok) || (k(a) < k(b) ? -1 : k(a) > k(b) ? 1 : 0) * dir).forEach(r => body.appendChild(r));
  }
  document.querySelectorAll('#or-list th[data-sort]').forEach(th => th.addEventListener('click', () => {
    const dir = th.classList.contains('sorted') && !th.classList.contains('desc') ? -1 : 1;
    sortBy(th, dir); keep('sort', [th.dataset.sort, dir]);
  }));
  if (Array.isArray(prefs.sort)) {
    const th = document.querySelector('#or-list th[data-sort="' + prefs.sort[0] + '"]');
    if (th) sortBy(th, prefs.sort[1] < 0 ? -1 : 1);
  }

  // ---- the cart
  let cart = {};
  try { cart = JSON.parse(localStorage.getItem(KEY) || '{}') || {}; } catch (_) { cart = {}; }
  const save = () => { try { localStorage.setItem(KEY, JSON.stringify(cart)); } catch (_) {} };
  const drawer = $('or-drawer'), shade = $('or-shade'), list = $('or-lines');
  function open(on) { drawer.hidden = shade.hidden = !on; }
  function add(id, runs) {
    const r = byId.get(String(id)); if (!r || r.dataset.ok !== '1') return;
    const m = meta(r);
    cart[id] = roundUp((cart[id] || 0) + runs, m.step, m.exact, m.full);
    save(); paint();
    const b = $('or-cart-open'); b.classList.remove('bump'); void b.offsetWidth; b.classList.add('bump');
  }
  function paint() {
    list.textContent = '';
    let n = 0, total = 0, bpcs = 0;
    for (const id of Object.keys(cart)) {
      const r = byId.get(id);
      if (!r || r.dataset.ok !== '1') { delete cart[id]; continue; }       // gone or unavailable since
      const mm = meta(r), k = copies(cart[id], mm.step, mm.exact, mm.full);
      n++; total += cart[id]; bpcs += k;
      const li = document.createElement('li');
      const img = document.createElement('img'); img.src = r.querySelector('img').src; img.alt = '';
      const nm = document.createElement('span'); nm.className = 'nm'; nm.textContent = r.dataset.name;
      const sm = document.createElement('small'); sm.className = 'or-bpc'; sm.textContent = k + ' BPC' + (mm.step > 1 ? ' · ' + mm.step + ' runs each' : ''); nm.appendChild(sm);
      const box = document.createElement('span'); box.className = 'or-runs';
      const input = document.createElement('input'); input.type = 'text'; input.inputMode = 'numeric'; input.value = cart[id];
      input.setAttribute('aria-label', 'Runs of ' + r.dataset.name);
      const set = v => { cart[id] = v; save(); paint(); };
      const dn = document.createElement('button'); dn.type = 'button'; dn.textContent = '−'; dn.setAttribute('aria-label', 'Fewer');
      const up = document.createElement('button'); up.type = 'button'; up.textContent = '+'; up.setAttribute('aria-label', 'More');
      dn.addEventListener('click', () => set(nudge(input, r, -1)));
      up.addEventListener('click', () => set(nudge(input, r, 1)));
      input.addEventListener('change', () => set(setRuns(input, r, input.value)));
      box.append(dn, input, up);
      const rm = document.createElement('button'); rm.type = 'button'; rm.className = 'rm'; rm.textContent = '✕'; rm.setAttribute('aria-label', 'Remove ' + r.dataset.name);
      rm.addEventListener('click', () => { delete cart[id]; save(); paint(); });
      li.append(img, nm, box, rm); list.appendChild(li);
    }
    save();
    const badge = $('or-cart-n'); badge.textContent = n; badge.hidden = !n;
    $('or-cart-empty').hidden = n > 0; $('or-order').disabled = !n;
    $('or-sum-n').textContent = n + (n === 1 ? ' blueprint' : ' blueprints'); $('or-sum-r').textContent = fmt(bpcs) + ' BPC · ' + fmt(total) + ' runs';
  }
  $('or-cart-open').addEventListener('click', () => open(true));
  $('or-cart-close').addEventListener('click', () => open(false));
  shade.addEventListener('click', () => open(false));
  document.addEventListener('keydown', e => { if (e.key === 'Escape') open(false); });
  $('or-clear').addEventListener('click', () => { cart = {}; save(); paint(); });

  async function post(url, body) {
    const r = await fetch(url, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(Object.assign({ csrf }, body)) });
    let d = {}; try { d = await r.json(); } catch (_) {}
    if (r.status === 401) { location.href = '/login'; throw new Error('Sign in again.'); }
    if (!r.ok) throw new Error(d.error || 'That didn\'t work. Try again.');
    return d;
  }
  $('or-order').addEventListener('click', async () => {
    const err = $('or-err'), btn = $('or-order'); err.hidden = true; btn.disabled = true;
    try {
      const d = await post('/order', { lines: Object.keys(cart).map(id => ({ id: +id, runs: cart[id] })), note: $('or-note').value, contract_to: toBox.value.trim() });
      cart = {}; save(); paint(); $('or-note').value = ''; open(false);
      $('or-done-id').textContent = '#' + d.id; $('or-done').showModal();
    } catch (e) { err.textContent = e.message; err.hidden = false; btn.disabled = false; }
  });
  $('or-done-x').addEventListener('click', () => $('or-done').close());

  // ---- bulk request
  const dlg = $('or-bulk'), out = $('or-bulk-out'), addBtn = $('or-bulk-add');
  let checked = [];
  $('or-bulk-open').addEventListener('click', () => { out.textContent = ''; addBtn.disabled = true; dlg.showModal(); });
  $('or-bulk-x').addEventListener('click', () => dlg.close());
  $('or-bulk-text').addEventListener('input', () => { addBtn.disabled = true; });
  $('or-bulk-check').addEventListener('click', async () => {
    out.textContent = ''; checked = [];
    try {
      const d = await post('/bulk', { text: $('or-bulk-text').value });
      const line = (a, b, cls) => { const el = document.createElement('div'); if (cls) el.className = cls; const x = document.createElement('span'); x.textContent = a; const y = document.createElement('span'); y.textContent = b; el.append(x, y); out.appendChild(el); };
      d.lines.forEach(l => {
        if (!l.available) return line(l.name, 'unavailable, left out', 'bad');
        checked.push(l);
        line(l.name, (l.asked === l.runs ? fmt(l.runs) + ' runs' : fmt(l.asked) + ' → ' + fmt(l.runs) + ' runs') + ' · ' + l.copies + ' BPC', l.asked === l.runs ? '' : 'up');
      });
      d.unknown.forEach(u => line(u, 'not recognised', 'bad'));
      if (!d.lines.length && !d.unknown.length) line('Nothing to read', '', 'bad');
      addBtn.disabled = !checked.length;
    } catch (e) { out.textContent = e.message; }
  });
  addBtn.addEventListener('click', () => {
    checked.forEach(l => add(l.id, l.runs));
    dlg.close(); $('or-bulk-text').value = ''; open(true);
  });

  // Officers: a status badge marks the blueprint unavailable (or available again). Logged.
  document.querySelectorAll('.or-badge-btn').forEach(b => b.addEventListener('click', async () => {
    const f = new FormData(); f.append('csrf', csrf); f.append('type_id', b.dataset.mark); f.append('unavailable', b.dataset.on === '1' ? '0' : '1');
    b.disabled = true;
    try {
      const r = await fetch('/stock/mark', { method: 'POST', body: f, credentials: 'same-origin' });
      if (r.ok) { location.reload(); return; }
    } catch (_) { /* stays as it was */ }
    b.disabled = false;
  }));

  paint(); filter();
})();

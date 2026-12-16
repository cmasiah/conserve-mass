// The order tracker on the customer site. Clicking a contract in "Your contracts" puts that
// job's route on the map and lays a slim status strip over the map's foot; while it is open
// the strip asks where the order stands every minute and moves on by itself, like a delivery
// tracker. Closing it brings back whatever the map showed before.
(() => {
  const tr = document.getElementById('hs-tracker'); if (!tr) return;
  const mapSrc = () => document.getElementById('hv-map-data');
  const q = s => tr.querySelector(s);
  const esc = v => String(v == null ? '' : v).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const when = iso => {
    const t = Date.parse(iso || ''); if (!t) return '';
    const m = Math.max(0, Math.round((Date.now() - t) / 60000));
    return m < 1 ? 'just now' : m < 60 ? m + 'm ago' : m < 1440 ? Math.round(m / 60) + 'h ago' : Math.round(m / 1440) + 'd ago';
  };
  let cur = null, at = null, prevMap = null, prevUrl = null, direct = false;

  function paint(d, first) {
    const n = d.stages.length, last = n - 1;
    const moved = !first && at !== null && (d.at !== at || !!d.cancelled !== tr.classList.contains('is-cancelled'));
    q('[data-tr-kind]').textContent = (d.kind === 'courier' ? 'Courier' : 'Bulk') + ' · ' + d.ref.toUpperCase();
    q('[data-tr-title]').textContent = d.title;
    q('[data-tr-facts]').innerHTML = d.facts.map(f => `<i>${esc(f[0])}</i> <b>${esc(f[1])}</b>`).join('');
    const box = q('[data-tr-steps]');
    if (box.children.length !== n) box.innerHTML = d.stages.map(() => '<li><i class="hs-node"></i><b></b><span></span></li>').join('');
    [...box.children].forEach((li, i) => {
      const done = i < d.at || (d.done && i === last);
      li.className = d.cancelled ? '' : done ? 'is-done' : i === d.at ? 'is-now' : '';
      li.querySelector('b').textContent = d.cancelled && i === 0 ? 'Cancelled' : d.stages[i];
      li.querySelector('span').textContent = when(d.times && d.times[i]);
      if (moved && i === d.at) { li.classList.add('just'); setTimeout(() => li.classList.remove('just'), 1600); }
    });
    tr.classList.toggle('is-cancelled', !!d.cancelled);
    tr.style.setProperty('--n', n);
    // the line fills up to the present step (set a beat later the first time, so it is seen to run)
    const fill = () => { q('[data-tr-fill]').style.width = (d.cancelled ? 0 : (d.at / last) * 100) + '%'; };
    if (first) { q('[data-tr-fill]').style.width = '0%'; requestAnimationFrame(() => setTimeout(fill, 80)); } else fill();
    at = d.at;
    // the same stage on its row in Your contracts
    const pill = document.querySelector(`tr[data-order="${d.ref}"] [data-stage]`);
    if (pill) {
      pill.textContent = d.label.toUpperCase();
      pill.className = 'hv-pill ' + (d.done ? 'hv-pill-ok' : d.cancelled ? 'hv-pill-cap' : 'hs-pill-live');
    }
  }
  function mark(ref) {
    document.querySelectorAll('tr[data-order]').forEach(r => r.classList.toggle('is-open', r.dataset.order === ref));
  }
  function show(d, opts) {
    const src = mapSrc();
    if (d.map !== undefined && src) {
      if (prevMap === null && !opts.direct) prevMap = src.textContent;
      src.textContent = JSON.stringify(d.map || {});
      if (window.hvMapReload) window.hvMapReload();
    }
    cur = d.ref; at = null;
    tr.hidden = false;
    paint(d, true);
    mark(cur);
  }
  async function get(ref, withMap) {
    const r = await fetch('/order/' + encodeURIComponent(ref) + '.json' + (withMap ? '?map=1' : ''), { credentials: 'same-origin', cache: 'no-store' });
    if (!r.ok || r.redirected) throw new Error('gone');
    return r.json();
  }
  async function open(ref) {
    try {
      const d = await get(ref, true);
      if (prevUrl === null) prevUrl = location.pathname + location.search;
      show(d, { direct: false });
      history.replaceState({ order: ref }, '', '/order/' + ref);
    } catch (e) { location.href = '/order/' + encodeURIComponent(ref); }      // signed out or gone: let the page say so
  }
  function close() {
    tr.hidden = true; cur = null; at = null; mark(null);
    if (direct || prevMap === null) { location.href = '/'; return; }          // opened by its own link: back to the quote page
    const src = mapSrc();
    src.textContent = prevMap; prevMap = null;
    if (window.hvMapReload) window.hvMapReload();
    history.replaceState({}, '', prevUrl || '/'); prevUrl = null;
  }
  async function poll() {
    if (!cur) return;
    try { const d = await get(cur, false); if (d.ref === cur) paint(d, false); } catch (e) { /* offline, or signed out: the next click says so */ }
  }

  // The strip sits inside the map's box: keep its own presses, wheel and right-clicks from
  // reaching the map (which would start a drag, zoom, or open the system menu under it).
  ['pointerdown', 'pointermove', 'mousedown', 'wheel', 'dblclick', 'contextmenu'].forEach(ev => tr.addEventListener(ev, e => e.stopPropagation()));
  tr.addEventListener('click', e => { e.stopPropagation(); if (e.target.closest('[data-tr-close]')) close(); });
  document.addEventListener('click', e => {
    const row = e.target.closest('tr[data-order]');
    if (!row || e.metaKey || e.ctrlKey || e.shiftKey || e.button) return;
    e.preventDefault();
    if (row.dataset.order === cur) return void close();
    open(row.dataset.order);
  });
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && cur && !tr.hidden) close(); });
  setInterval(() => { if (!document.hidden) poll(); }, 60 * 1000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });

  // Opened by its own link (/order/<ref>): the page came with the order and its map already.
  let first = null;
  try { first = JSON.parse(document.getElementById('hs-order-data').textContent); } catch (e) { first = null; }
  if (first) { direct = true; show(first, { direct: true }); }
})();

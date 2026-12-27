/* Shared by the ORE-styled industry pages: in-place updates, tag filters, search, copy and shortcuts.
   A page opts in with #live; links and forms with data-live swap #live without a reload. */
(() => {
  const root = () => document.getElementById('live');
  let tag = '';
  const toast = msg => {
    const t = document.createElement('div');
    t.className = 'ore-toast'; t.textContent = msg; document.body.appendChild(t);
    setTimeout(() => t.remove(), 4000);
  };
  const applyFilters = () => {
    const live = root(); if (!live) return;
    const q = (live.querySelector('[data-search]') || {}).value;
    const needle = (q || '').trim().toLowerCase();
    live.querySelectorAll('[data-tags], [data-find]').forEach(row => {
      const tagOk = !tag || (row.dataset.tags || '').split(' ').includes(tag);
      const findOk = !needle || (row.textContent || '').toLowerCase().includes(needle);
      row.classList.toggle('is-hidden', !(tagOk && findOk));
    });
    live.querySelectorAll('[data-tag]').forEach(b => b.setAttribute('aria-pressed', String((b.dataset.tag || '') === tag)));
  };
  // Where a row's name copies on a click, so do the counts beside it (runs, makes, units):
  // a click copies the name and that number, without commas, ready to paste to a seller.
  // Only whole counts shown as plain numbers; prices, days and percentages are left alone.
  const markCounts = root => (root || document).querySelectorAll('td span[data-copy]').forEach(name => {
    const tr = name.closest('tr'); if (!tr) return;
    tr.querySelectorAll('td.num[data-v]').forEach(td => {
      const shown = td.textContent.trim(), v = Number(td.dataset.v);
      if (/^\d[\d,]*$/.test(shown) && Number.isInteger(v) && v > 0 && v === Number(shown.replace(/,/g, ''))) td.dataset.copyN = String(v);
    });
  });
  const reinit = live => {
    markCounts(live);
    if (window.cmassSortable) window.cmassSortable(live);
    if (window.cmassGroups) window.cmassGroups(live);
    if (window.cmassFolds) window.cmassFolds(live);
    const pg = document.querySelector('script[src*="pager.js"]');
    if (pg && live.querySelector('table[data-page-size]')) { const n = document.createElement('script'); n.src = pg.src.split('?')[0] + '?r=' + Date.now(); document.body.appendChild(n); }
    applyFilters();
    document.dispatchEvent(new CustomEvent('cmass:live', { detail: live }));   // charts and the like redraw
  };
  let busy = false;
  const swap = async (url, trigger, push) => {
    const live = root(); if (!live || busy) return;
    busy = true; live.classList.add('is-loading');
    let spin;
    if (trigger) { spin = document.createElement('i'); spin.className = 'ore-spin'; trigger.appendChild(spin); trigger.disabled = true; }
    try {
      const r = await fetch(url, { headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
      const next = doc.getElementById('live');
      if (!next) throw new Error('no content');
      const search = (live.querySelector('[data-search]') || {}).value || '';
      const y = window.scrollY, open = [...live.querySelectorAll('details[open]')].map(d => d.className);
      live.innerHTML = next.innerHTML;
      const box = live.querySelector('[data-search]'); if (box) box.value = search;
      live.querySelectorAll('details').forEach(d => { if (open.includes(d.className) && d.className) d.open = true; });
      if (push) history.replaceState(null, '', url);
      reinit(live); window.scrollTo(0, y);
    } catch (e) { toast('Could not update: ' + e.message); }
    finally { busy = false; live.classList.remove('is-loading'); if (spin) { spin.remove(); } if (trigger) trigger.disabled = false; }
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => markCounts());
  else markCounts();
  // For other scripts: read this page again and swap its content in place (no reload).
  window.oreSwap = url => swap(url || location.href, null, false);
  document.addEventListener('click', e => {
    const a = e.target.closest('a[data-live]');
    if (a && !e.metaKey && !e.ctrlKey && !e.shiftKey) { e.preventDefault(); swap(a.href, null, true); return; }
    const b = e.target.closest('[data-tag]');
    if (b) { tag = b.dataset.tag || ''; applyFilters(); return; }
    // one COPIED at a time, however often and wherever you click
    const copied = (el, text) => window.cmassCopy(text).then((ok) => {
      if (!ok) { toast('Copy failed'); return; }
      document.querySelectorAll('.ore-copied').forEach(x => x.remove());
      const p = document.createElement('span'); p.className = 'ore-copied'; p.textContent = 'COPIED';
      el.appendChild(p); setTimeout(() => p.remove(), 1200);
    });
    // A count beside a copyable name copies both: "Reinforced Carbon Fiber 290800".
    const n = e.target.closest('td[data-copy-n]');
    if (n && !e.target.closest('a, button, input, select, textarea, label, [data-copy]')) {
      const name = n.parentElement.querySelector('span[data-copy]');
      if (name) { copied(n, (name.dataset.copy || name.textContent.trim()) + ' ' + n.dataset.copyN); return; }
    }
    const c = e.target.closest('[data-copy]');
    if (c) {
      const flash = c.querySelector('.ore-copied');           // never copy the COPIED mark itself
      copied(c, c.dataset.copy || (flash ? c.textContent.replace(flash.textContent, '') : c.textContent).trim());
    }
  });
  document.addEventListener('change', e => {
    const f = e.target.closest('form[data-live]');
    if (f) { e.preventDefault(); swap(f.action + (f.action.includes('?') ? '&' : '?') + new URLSearchParams(new FormData(f)), null, true); }
  });
  document.addEventListener('submit', e => { if (e.target.closest('form[data-live]')) e.preventDefault(); });
  document.addEventListener('input', e => { if (e.target.matches('[data-search]')) applyFilters(); });
  document.addEventListener('keydown', e => {
    const box = document.querySelector('[data-search]');
    if (e.key === '/' && box && !/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) { e.preventDefault(); box.focus(); }
    else if (e.key === 'Escape' && document.activeElement === box) { box.value = ''; box.blur(); applyFilters(); }
  });
  const live = root();
  const every = live && parseInt(live.dataset.poll || '0', 10);
  if (every) setInterval(() => { if (!document.hidden && !/INPUT|SELECT/.test(document.activeElement.tagName)) swap(location.href, null, false); }, every * 1000);
  applyFilters();
})();

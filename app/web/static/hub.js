// The customer hub (Discord → Customers): a click on a customer opens their panel beside the
// list without leaving the page; the search box filters the list and the inbox by any name
// they go by (characters, corps, Discord). The address keeps #g<id> so a reload or a form's
// redirect lands on the same customer.
(() => {
  const detail = document.getElementById('hub-detail');
  const list = document.querySelector('.hub-list');
  if (!detail || !list) return;
  const rows = () => [...list.querySelectorAll('tr.hub-row')];
  const mark = gid => rows().forEach(r => r.classList.toggle('on', r.dataset.gid === String(gid)));

  async function open(gid, push) {
    if (!gid) return;
    mark(gid);
    const shown = detail.querySelector('.hub-card');
    if (!shown || shown.dataset.gid !== String(gid)) {
      try {
        const r = await fetch('/discord/customers/' + gid, { credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } });
        if (!r.ok) throw new Error(String(r.status));
        detail.innerHTML = await r.text();
        if (window.cmassSortable) window.cmassSortable(detail);
      } catch (_) {
        detail.innerHTML = '<span class="ore-empty">Couldn\'t load, try again</span>';
      }
    }
    if (push && location.hash !== '#g' + gid) history.replaceState(null, '', '#g' + gid);
  }

  list.addEventListener('click', e => {
    const row = e.target.closest('tr.hub-row');
    if (row && !e.target.closest('a, button, input, select')) open(row.dataset.gid, true);
  });
  list.addEventListener('keydown', e => {
    const row = e.target.closest('tr.hub-row');
    if (row && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); open(row.dataset.gid, true); }
  });
  const fromHash = () => { const m = /^#g(\d+)$/.exec(location.hash); if (m) open(m[1], false); };
  addEventListener('hashchange', fromHash);
  const first = detail.querySelector('.hub-card');
  if (/^#g\d+$/.test(location.hash)) fromHash(); else if (first) mark(first.dataset.gid);
  if (location.hash === '#inbox') {                   // the link in the "alt corp link requested" DM
    const box = document.getElementById('hub-inbox'), b = document.querySelector('[data-more="hub-inbox"]');
    if (box) { box.hidden = false; if (b) b.setAttribute('aria-expanded', 'true'); box.scrollIntoView({ block: 'start' }); }
  }

  // One search for every name: the list, and the inbox (opened when something matches there)
  const q = document.getElementById('hub-q');
  const inbox = document.getElementById('hub-inbox');
  const none = document.getElementById('hub-none');
  q && q.addEventListener('input', () => {
    const t = q.value.trim().toLowerCase();
    let shown = 0, inInbox = 0;
    rows().forEach(r => { const ok = !t || r.dataset.search.includes(t) || r.textContent.toLowerCase().includes(t); r.hidden = !ok; shown += ok; });
    if (inbox) inbox.querySelectorAll('[data-search]').forEach(r => { const ok = !t || r.dataset.search.includes(t); r.hidden = !ok; inInbox += ok && !!t; });
    if (none) none.hidden = shown > 0 || !t;
    if (inbox && t && inInbox && inbox.hidden) { inbox.hidden = false; const b = document.querySelector('[data-more="hub-inbox"]'); if (b) b.setAttribute('aria-expanded', 'true'); }
    const vis = rows().filter(r => !r.hidden);
    if (t && vis.length === 1) open(vis[0].dataset.gid, true);
  });
})();

/* Industry › Planner: the add box (search, runs for reactions), in-place saves, and the one
   tree (pick a product to see its parts and its share; hover a part to see what it is made
   from and goes into; split the tree per product). */
(() => {
  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => [...(r || document).querySelectorAll(s)];
  const fmt = n => Math.round(n).toLocaleString('en-US');

  // Keep the scroll position across the reload a save causes.
  const KEY = 'pl-scroll';
  try { const y = sessionStorage.getItem(KEY); if (y) { sessionStorage.removeItem(KEY); window.scrollTo(0, +y); } } catch (_) { /* private mode */ }
  const keep = () => { try { sessionStorage.setItem(KEY, String(window.scrollY)); } catch (_) { /* private mode */ } };
  document.addEventListener('submit', e => {
    const f = e.target.closest('.ore-hud.pl form');
    if (!f || e.defaultPrevented) return;
    keep();
    if (!f.hasAttribute('data-post')) return;
    // A Manufacturing route: post it here and stay on this page.
    e.preventDefault();
    // A page with a tree is drawn by script, so it is read again whole; any other page
    // (the steps of the build workspace) swaps its content in place.
    const inPlace = window.oreSwap && !document.getElementById('pn-tree') && !document.getElementById('pl-tree');
    const body = new FormData(f);
    if (e.submitter && e.submitter.name) body.append(e.submitter.name, e.submitter.value);   // the button that was pressed counts
    fetch(f.action, { method: 'POST', body, headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' })
      .then(() => (inPlace ? window.oreSwap() : location.reload()));
  });
  // A field that saves when you leave it or press Enter.
  document.addEventListener('change', e => {
    const f = e.target.closest('form[data-auto]');
    if (f) f.requestSubmit();
  });

  // ---- add box
  const q = $('#pl-q');
  if (q) {
    const list = $('#pl-results'), type = $('#pl-type'), go = $('#pl-go'), units = $('#pl-units');
    const makes = $('#pl-makes'), label = $('#pl-units-l');
    let item = null, timer = 0, on = -1;
    const secs = s => { const d = s / 86400; return d >= 1 ? d.toFixed(1) + ' d' : (s / 3600).toFixed(1) + ' h'; };
    const readout = () => {
      if (!item || item.activity !== 'reaction') { makes.hidden = true; return; }
      const runs = parseInt(String(units.value).replace(/[^0-9]/g, ''), 10) || 0;
      const jobs = Math.max(1, Math.ceil(runs / (item.per_job || 250)));
      makes.hidden = false;
      makes.innerHTML = '<b>' + fmt(runs) + '</b> runs make <b>' + fmt(runs * item.per_run) + '</b> units · ' + jobs + ' job' + (jobs === 1 ? '' : 's') +
        ' · ' + secs(Math.min(runs, item.per_job || runs) * (item.run_seconds || item.seconds)) + ' a job';
    };
    const pick = async r => {
      list.hidden = true; q.value = r.name; type.value = r.type_id;
      const res = await fetch('/industry/planner/item?type_id=' + r.type_id, { credentials: 'same-origin' });
      if (!res.ok) return;
      item = await res.json();
      const rx = item.activity === 'reaction';
      label.textContent = rx ? 'Runs' : 'Quantity';
      units.value = rx ? item.per_job : 1;
      $('#pl-me').value = item.me; $('#pl-te').value = item.te;
      for (const id of ['pl-me-f', 'pl-te-f', 'pl-bpo-f']) $('#' + id).hidden = rx;
      go.disabled = false; readout(); units.focus(); units.select();
    };
    const show = rows => {
      list.innerHTML = ''; on = -1;
      rows.forEach(r => {
        const li = document.createElement('li');
        const img = document.createElement('img'); img.src = '/img/types/' + r.type_id + '/icon?size=32'; img.width = 20; img.height = 20; img.alt = '';
        const name = document.createElement('span'); name.textContent = r.name;
        const g = document.createElement('small'); g.textContent = r.activity === 'reaction' ? 'reaction' : r.group;
        li.append(img, name, g); li.addEventListener('mousedown', e => { e.preventDefault(); pick(r); });
        li._row = r; list.appendChild(li);
      });
      list.hidden = !rows.length;
    };
    q.addEventListener('input', () => {
      clearTimeout(timer); go.disabled = true; type.value = ''; item = null; readout();
      const v = q.value.trim();
      if (v.length < 2) { list.hidden = true; return; }
      timer = setTimeout(async () => {
        const res = await fetch('/industry/manufacturing/search?q=' + encodeURIComponent(v), { credentials: 'same-origin' });
        if (res.ok) show(await res.json());
      }, 150);
    });
    q.addEventListener('keydown', e => {
      const items = $$('li', list);
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault(); if (!items.length) return;
        on = (on + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
        items.forEach((li, i) => li.classList.toggle('is-on', i === on));
      } else if (e.key === 'Enter' && !list.hidden && items.length) { e.preventDefault(); pick(items[Math.max(on, 0)]._row); }
      else if (e.key === 'Escape') list.hidden = true;
    });
    q.addEventListener('blur', () => setTimeout(() => { list.hidden = true; }, 120));
    units.addEventListener('input', readout);
  }
})();

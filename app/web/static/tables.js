/* Shared page behaviour: foldable sections, click-to-sort columns, expandable groups.
   Folding uses a CSS class (not <details>), so large tables always reappear on expand. */
(() => {
  const store = {
    get(k) { try { return JSON.parse(localStorage.getItem(k)); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} },
  };

  // ---- Foldable sections: <section class="fold open" data-fold="id"><button class="fold-head">
  const folds = store.get('cmass.folds') || {};
  // Also called by pages that swap their content in place (Manufacturing), for the new sections.
  window.cmassFolds = (root = document) => root.querySelectorAll('.fold').forEach(sec => {
    if (sec.dataset.foldReady) return;
    sec.dataset.foldReady = '1';
    const id = sec.dataset.fold;
    if (id && id in folds) sec.classList.toggle('open', folds[id]);
    sec.querySelector('.fold-head').addEventListener('click', () => {
      const open = sec.classList.toggle('open');
      if (id) { folds[id] = open; store.set('cmass.folds', folds); }
    });
  });
  window.cmassFolds(document);
  // Expand / collapse every foldable section inside root (remembered like single clicks).
  window.cmassFoldAll = (open, root = document) => {
    root.querySelectorAll('.fold').forEach(sec => {
      sec.classList.toggle('open', open);
      if (sec.dataset.fold) folds[sec.dataset.fold] = open;
    });
    store.set('cmass.folds', folds);
  };

  // ---- Sortable tables: <table class="sortable"><th data-sort="num|text" [data-default="desc"]>
  // A table with several <tbody> elements (grouped rows) sorts whole groups by their first row.
  // Rows marked data-pin="bottom" stay at the bottom whatever the sort (in their own order).
  // data-sort-key on the table names where its sort is remembered (else page + position).
  const value = (row, i, type) => {
    const cell = row.cells[i];
    if (!cell) return type === 'num' ? -Infinity : '';
    const raw = cell.dataset.v ?? cell.textContent.trim();
    return type === 'num' ? number(raw) : raw.toLowerCase();
  };
  // A number from shown text: 1,234 · 11.06M · 2.5k · 12% (a data-v on the cell always wins).
  const number = raw => {
    const m = String(raw).replace(/,/g, '').match(/(-?\d+(?:\.\d+)?)\s*([kKmMbBtT])?(?![a-zA-Z³²])/);
    if (!m) return 0;
    return parseFloat(m[1]) * ({ k: 1e3, m: 1e6, b: 1e9, t: 1e12 }[(m[2] || '').toLowerCase()] || 1);
  };
  // Exposed so pages that swap tables in place (Assets) can make the new ones sortable.
  const sortable = (table, ti) => {
    if (table.dataset.sortReady) return;
    table.dataset.sortReady = '1';
    const heads = [...table.tHead.rows[0].cells];
    const key = 'cmass.sort.' + (table.dataset.sortKey || (location.pathname + '.' + ti));
    let current = null;
    // Groups (<tbody class="pg"> with a .pg-head row): the items sort inside each group and the
    // groups sort by their head row, so an item never leaves its group.
    const sortGroups = (i, dir, type, th, remember) => {
      const cmp = (a, b) => { const x = value(a, i, type), y = value(b, i, type);
        const c = type === 'num' ? x - y : x.localeCompare(y); return dir === 'asc' ? c : -c; };
      const bodies = [...table.tBodies];
      bodies.forEach(tb => {
        const rows = [...tb.rows].filter(r => !r.classList.contains('pg-head'));
        rows.sort(cmp).forEach(r => tb.appendChild(r));
      });
      bodies.sort((a, b) => cmp(a.querySelector('.pg-head'), b.querySelector('.pg-head')))
            .forEach(tb => table.appendChild(tb));
      current = [i, dir];
      heads.forEach(h => h.removeAttribute('aria-sort'));
      th.setAttribute('aria-sort', dir === 'asc' ? 'ascending' : 'descending');
      if (remember) store.set(key, [i, dir]);
    };
    const sortBy = (i, dir, remember = true) => {
      const th = heads[i], type = th.dataset.sort;
      if (table.hasAttribute('data-pgroups')) return sortGroups(i, dir, type, th, remember);
      const grouped = table.tBodies.length > 1;
      const units = grouped ? [...table.tBodies] : [...table.tBodies[0].rows];
      const rowOf = u => grouped ? u.rows[0] : u;
      const pinned = u => rowOf(u).dataset.pin === 'bottom' ? 1 : 0;
      units.sort((a, b) => {
        const p = pinned(a) - pinned(b);
        if (p) return p;
        const x = value(rowOf(a), i, type), y = value(rowOf(b), i, type);
        const c = type === 'num' ? x - y : x.localeCompare(y);
        return dir === 'asc' ? c : -c;
      });
      current = [i, dir];
      const parent = grouped ? table : table.tBodies[0];
      units.forEach(u => parent.appendChild(u));
      heads.forEach(h => h.removeAttribute('aria-sort'));
      th.setAttribute('aria-sort', dir === 'asc' ? 'ascending' : 'descending');
      if (remember) store.set(key, [i, dir]);
    };
    heads.forEach((th, i) => {
      if (!th.dataset.sort) return;
      th.classList.add('sort-th');
      th.addEventListener('click', () => {
        const cur = th.getAttribute('aria-sort');
        const dir = cur ? (cur === 'ascending' ? 'desc' : 'asc')
                        : (th.dataset.default || (th.dataset.sort === 'num' ? 'desc' : 'asc'));
        sortBy(i, dir);
      });
    });
    const saved = store.get(key);
    if (saved && heads[saved[0]] && heads[saved[0]].dataset.sort) sortBy(saved[0], saved[1], false);
    // Re-apply the current sort (e.g. after a row was pinned or unpinned).
    table.cmassResort = () => {
      if (current) { sortBy(current[0], current[1], false); return; }
      const body = table.tBodies[0];
      [...body.rows].filter(r => r.dataset.pin === 'bottom').forEach(r => body.appendChild(r));
    };
  };
  document.querySelectorAll('table.sortable').forEach(sortable);
  window.cmassSortable = root => root.querySelectorAll('table.sortable').forEach(
    t => sortable(t, [...document.querySelectorAll('table.sortable')].indexOf(t)));

  // ---- Fold a group of rows: <tbody class="pg" data-g="name"> with a .pg-head row; remembered.
  const PG = 'cmass.pgroups';
  window.cmassPlanGroups = (root = document) => {
    const closed = new Set(store.get(PG) || []);
    root.querySelectorAll('tbody.pg').forEach(tb => {
      tb.classList.toggle('closed', closed.has(tb.dataset.g));
      const head = tb.querySelector('.pg-head');
      if (!head || head.dataset.pgReady) return;
      head.dataset.pgReady = '1';
      head.addEventListener('click', e => {
        // Leave clicks on the head's own controls alone (the page group around the table is a <details> too).
        const hit = e.target.closest('a, button, input, select, textarea, label, details, form');
        if (hit && head.contains(hit)) return;
        const set = new Set(store.get(PG) || []);
        const shut = tb.classList.toggle('closed');
        (shut ? set.add : set.delete).call(set, tb.dataset.g);
        store.set(PG, [...set]);
      });
    });
  };
  window.cmassPlanGroups(document);

  // ---- Expandable groups: <tbody class="grp"><tr class="grp-row">…</tr><tr class="grp-item">…
  window.cmassGroups = root => root.querySelectorAll('tbody.grp').forEach(tb => {
    if (tb.dataset.grpReady) return;
    tb.dataset.grpReady = '1';
    const head = tb.querySelector('.grp-row');
    if (!head || !tb.querySelector('.grp-item')) return;
    head.addEventListener('click', e => {
      // Links, buttons and fields work as usual; a form around the whole table doesn't count.
      if (e.target.closest('a, button, input, select, textarea, label')) return;
      const f = e.target.closest('form');
      if (f && head.contains(f)) return;
      tb.classList.toggle('open');
    });
  });
  window.cmassGroups(document);
})();

// tabletools.js — table tools: search, a "not done" filter, sortable columns and pages of 25.
// Markup: <div data-tt data-tt-size="25"> holding
//   <input data-tt-search>                 rows whose text doesn't match are hidden
//   <input type="checkbox" data-tt-filter> hides rows marked data-done="1"
//   <table> with <th data-sort="num|text"> (click to sort; td[data-v] = sort value)
//   <span data-tt-pager> with <button data-tt-prev>, <span data-tt-pos>, <button data-tt-next>
(() => {
  document.querySelectorAll('[data-tt]').forEach(box => {
    const table = box.querySelector('table');
    const tbody = table && table.tBodies[0];
    if (!tbody) return;
    const size = +box.dataset.ttSize || 25;
    const all = [...tbody.rows];
    const search = box.querySelector('[data-tt-search]');
    const filter = box.querySelector('[data-tt-filter]');
    const pos = box.querySelector('[data-tt-pos]');
    const prev = box.querySelector('[data-tt-prev]');
    const next = box.querySelector('[data-tt-next]');
    let page = 0, sortCol = -1, dir = 1;

    const val = (tr, i, kind) => {
      const td = tr.cells[i];
      if (!td) return kind === 'num' ? -Infinity : '';
      const v = td.dataset.v != null ? td.dataset.v : td.textContent.trim();
      return kind === 'num' ? (parseFloat(String(v).replace(/[, ]/g, '')) || 0) : v.toLowerCase();
    };
    function render() {
      const q = (search && search.value || '').trim().toLowerCase();
      const only = filter && filter.checked;
      let rows = all.filter(tr => (!q || tr.textContent.toLowerCase().includes(q))
                                  && (!only || tr.dataset.done !== '1'));
      if (sortCol >= 0) {
        const kind = table.tHead.rows[0].cells[sortCol].dataset.sort;
        rows = rows.slice().sort((a, b) => {
          const x = val(a, sortCol, kind), y = val(b, sortCol, kind);
          return (x < y ? -1 : x > y ? 1 : 0) * dir;
        });
      }
      const pages = Math.max(1, Math.ceil(rows.length / size));
      page = Math.min(page, pages - 1);
      all.forEach(tr => { tr.hidden = true; });
      rows.forEach(tr => tbody.appendChild(tr));
      rows.slice(page * size, page * size + size).forEach(tr => { tr.hidden = false; });
      if (pos) pos.textContent = rows.length ? `${page * size + 1}–${Math.min(rows.length, page * size + size)} of ${rows.length}` : 'none';
      if (prev) prev.disabled = page === 0;
      if (next) next.disabled = page >= pages - 1;
    }
    [...table.tHead.rows[0].cells].forEach((th, i) => {
      if (!th.dataset.sort) return;
      th.classList.add('sort-th');
      th.tabIndex = 0;
      const go = () => {
        dir = sortCol === i ? -dir : (th.dataset.sort === 'num' ? -1 : 1);
        sortCol = i;
        table.querySelectorAll('th').forEach(h => h.removeAttribute('aria-sort'));
        th.setAttribute('aria-sort', dir > 0 ? 'ascending' : 'descending');
        page = 0;
        render();
      };
      th.addEventListener('click', go);
      th.addEventListener('keydown', e => { if (e.key === 'Enter') go(); });
    });
    if (search) search.addEventListener('input', () => { page = 0; render(); });
    if (filter) filter.addEventListener('change', () => { page = 0; render(); });
    if (prev) prev.addEventListener('click', () => { page -= 1; render(); });
    if (next) next.addEventListener('click', () => { page += 1; render(); });
    render();
  });
})();

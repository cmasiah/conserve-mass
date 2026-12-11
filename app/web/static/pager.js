/* Shared table paging: <table data-page-size="10">. Every row stays in the page, so sorting
   (tables.js) still orders all of them; this only shows one page of the sorted rows.
   Rows marked data-hide-default are left out until the table's "show all" box
   (<input data-pager-extra="tableId">) is ticked. Rows marked data-out (a filter) never show. */
(() => {
  const setup = table => {
    if (table.dataset.pagerReady) return;
    table.dataset.pagerReady = '1';
    const size = parseInt(table.dataset.pageSize, 10) || 10;
    const body = table.tBodies[0];
    let page = 0, showExtra = false;
    const nav = document.createElement('div');
    nav.className = 'pager small';
    table.after(nav);
    const render = () => {
      const rows = [...body.rows].filter(r => !r.hasAttribute('data-out') && (showExtra || !r.hasAttribute('data-hide-default')));
      [...body.rows].forEach(r => { r.hidden = true; });
      const pages = Math.max(1, Math.ceil(rows.length / size));
      page = Math.min(page, pages - 1);
      rows.slice(page * size, (page + 1) * size).forEach(r => { r.hidden = false; });
      nav.hidden = rows.length <= size;
      nav.innerHTML = '';
      const btn = (label, to, off) => { const b = document.createElement('button'); b.type = 'button';
        b.className = 'small subtle'; b.textContent = label; b.disabled = off; b.onclick = () => { page = to; render(); }; return b; };
      const info = document.createElement('span');
      info.className = 'muted'; info.textContent = ` ${page * size + 1}–${Math.min(rows.length, (page + 1) * size)} of ${rows.length} `;
      nav.append(btn('‹ Prev', page - 1, page === 0), info, btn('Next ›', page + 1, page >= pages - 1));
    };
    // Sorting reorders the rows: show the first page of the new order.
    new MutationObserver(() => { page = 0; render(); }).observe(body, { childList: true });
    const extra = document.querySelector(`[data-pager-extra="${table.id}"]`);
    if (extra) extra.addEventListener('change', () => { showExtra = extra.checked; page = 0; render(); });
    // A page's own filter marks rows data-out, then asks for a fresh first page.
    table.addEventListener('pager:refresh', () => { page = 0; render(); });
    render();
  };
  window.cmassPager = (root = document) => root.querySelectorAll('table[data-page-size]').forEach(setup);
  window.cmassPager();
})();

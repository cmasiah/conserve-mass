/* The Projects drawer on the Build page: the save box says what it will do. A name that is
   already saved updates that project, so the button reads "Update <name>" as you type it. */
(() => {
  const paint = (inp) => {
    const f = inp.closest('form[data-pj-names]'); if (!f) return;
    const b = f.querySelector('[data-pj-save]'); if (!b) return;
    let names = [];
    try { names = JSON.parse(f.dataset.pjNames || '[]'); } catch (_) { /* none */ }
    const typed = inp.value.trim().toLowerCase();
    const hit = typed && names.find((n) => String(n).toLowerCase() === typed);
    b.textContent = hit ? 'Update ' + hit : 'Save as new';
    b.classList.toggle('is-ask', !!hit);
  };
  // Saving, updating or deleting a project reloads the page: the pop-up comes back open. Opening a
  // project or starting a new build changes what is on screen, so it stays closed.
  const dlg = document.getElementById('bw-projects-dlg');
  if (dlg) {
    dlg.addEventListener('submit', (e) => {
      const to = e.target.getAttribute('action') || '';
      try { if (!/\/(load|clear|bulk-add)$/.test(to)) sessionStorage.setItem('bw-pj-open', '1'); } catch (_) { /* private mode */ }
    });
    try { if (sessionStorage.getItem('bw-pj-open')) { sessionStorage.removeItem('bw-pj-open'); if (!dlg.open) dlg.showModal(); } } catch (_) { /* private mode */ }
  }
  // A pop-up's table tools: a search box and a row of kinds over one table (data-filter = its id).
  // A row shows when its words hold the search and its data-kind holds the kind picked.
  const isk = v => v >= 1e9 ? (v / 1e9).toFixed(2) + 'B' : v >= 1e6 ? (v / 1e6).toFixed(2) + 'M' : v >= 1e3 ? (v / 1e3).toFixed(1) + 'K' : String(Math.round(v));
  function filterTable(tools) {
    const table = document.getElementById(tools.dataset.filter);
    if (!table) return;
    const q = ((tools.querySelector('[data-filter-q]') || {}).value || '').trim().toLowerCase();
    const on = tools.querySelector('[data-filter-v][aria-pressed="true"]'), kind = on ? on.dataset.filterV : '';
    let shown = 0, sum = 0;
    const rows = [...table.tBodies[0].rows];
    for (const r of rows) {
      const ok = (!q || r.cells[0].textContent.toLowerCase().includes(q)) && (!kind || (' ' + (r.dataset.kind || '') + ' ').includes(' ' + kind + ' '));
      r.hidden = !ok;
      if (ok) { shown += 1; sum += parseFloat(r.dataset.isk || '0'); }
    }
    const n = tools.querySelector('[data-filter-n]');
    if (n) n.textContent = `${shown} of ${rows.length} · ${isk(sum)}`;
  }
  document.addEventListener('click', (e) => {
    const b = e.target.closest && e.target.closest('[data-filter] [data-filter-v]');
    if (!b) return;
    const tools = b.closest('[data-filter]');
    tools.querySelectorAll('[data-filter-v]').forEach(x => x.setAttribute('aria-pressed', x === b ? 'true' : 'false'));
    filterTable(tools);
  });
  document.addEventListener('input', (e) => { const t = e.target.closest && e.target.closest('[data-filter]'); if (t && e.target.matches('[data-filter-q]')) filterTable(t); });
  document.querySelectorAll('[data-filter]').forEach(filterTable);
  document.addEventListener('input', (e) => { if (e.target.matches && e.target.matches('form[data-pj-names] input[name=name]')) paint(e.target); });
})();

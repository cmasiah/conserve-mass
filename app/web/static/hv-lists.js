// Map lists on Setup (tether, kick-out, jammed): filter by system or region, tick rows (or
// all shown) and Remove selected. The tables sort like every other (tables.js).
(() => {
  for (const box of document.querySelectorAll('[data-sys-list]')) {
    const rows = () => [...box.querySelectorAll('tbody tr')];
    const ticks = () => [...box.querySelectorAll('tbody input[name="system_id"]')];
    const rm = box.querySelector('[data-sys-rm]');
    const all = box.querySelector('[data-sys-all]');
    const sync = () => {
      const n = ticks().filter(t => t.checked).length;
      if (rm) { rm.disabled = !n; rm.textContent = n ? `Remove ${n}` : 'Remove selected'; }
      if (all) { const shown = ticks().filter(t => !t.closest('tr').hidden); all.checked = !!shown.length && shown.every(t => t.checked); }
    };
    box.addEventListener('change', e => {
      if (e.target === all) ticks().forEach(t => { if (!t.closest('tr').hidden) t.checked = all.checked; });
      sync();
    });
    const f = box.querySelector('[data-sys-filter]');
    f && f.addEventListener('input', () => {
      const q = f.value.trim().toLowerCase();
      rows().forEach(r => { r.hidden = !!q && !r.dataset.search.includes(q); });
      sync();
    });
  }
})();

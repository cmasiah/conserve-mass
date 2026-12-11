/* The fit pop-up (like the in-game fitting window) for any [data-fit] ship link: Ships and Doctrines.
   The hovers inside it are the page's own (tips.js), which follows an open dialog. */
(() => {
  const dlg = document.getElementById('fit-dlg');
  document.addEventListener('click', async e => {
    const b = e.target.closest('[data-fit]');
    if (b) {
      e.preventDefault(); e.stopPropagation();
      const q = b.dataset.fitDoctrine ? '?doctrine=' + encodeURIComponent(b.dataset.fitDoctrine) : '';   // opened from a doctrine: checked against that one
      const r = await fetch('/industry/ships/' + b.dataset.fit + '/fit' + q);
      dlg.innerHTML = r.ok ? await r.text() : '<div class="fitwin"><p class="muted">Could not load the fit.</p><button type="button" class="btn small" data-fit-close>Close</button></div>';
      if (!dlg.open) dlg.showModal();
      return;
    }
    if (e.target.closest('[data-fit-close]') || e.target === dlg) dlg.close();
  }, true);
})();

/* The fit pop-up (like the in-game fitting window) for any [data-fit] ship link: Ships and Doctrines. */
(() => {
  const dlg = document.getElementById('fit-dlg');
  document.addEventListener('click', async e => {
    const b = e.target.closest('[data-fit]');
    if (b) {
      e.preventDefault(); e.stopPropagation();
      const r = await fetch('/industry/ships/' + b.dataset.fit + '/fit');
      dlg.innerHTML = r.ok ? await r.text() : '<div class="fitwin"><p class="muted">Could not load the fit.</p><button type="button" class="btn small" data-fit-close>Close</button></div>';
      if (!dlg.open) dlg.showModal();
      return;
    }
    if (e.target.closest('[data-fit-close]') || e.target === dlg) dlg.close();
  }, true);
  // Module hover: one fixed-position label inside the dialog, so the window's edge never clips it.
  let tip = null;
  const hide = () => { if (tip) tip.hidden = true; };
  dlg.addEventListener('mouseover', e => {
    const m = e.target.closest('[data-fw-tip]');
    if (!m) return hide();
    if (!tip || !tip.isConnected) { tip = document.createElement('div'); tip.className = 'fw-tip'; dlg.appendChild(tip); }
    tip.textContent = m.dataset.fwTip; tip.hidden = false;
    const r = m.getBoundingClientRect(), t = tip.getBoundingClientRect();
    const x = Math.min(Math.max(8, r.left + r.width / 2 - t.width / 2), window.innerWidth - t.width - 8);
    const y = r.top - t.height - 8 < 8 ? r.bottom + 8 : r.top - t.height - 8;
    tip.style.left = x + 'px'; tip.style.top = y + 'px';
  });
  dlg.addEventListener('mouseleave', hide);
  dlg.addEventListener('close', hide);
})();

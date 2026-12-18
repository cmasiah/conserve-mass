/* Cherry Orchard's side panes: busy buttons on save, a sparkling Save beside ✕ while a form is edited,
   and / to filter the leave-out list. */
(() => {
  document.addEventListener('input', e => {
    const pane = e.target.closest('.dock-pane');
    if (pane && e.target.closest('.dock-form') && !e.target.matches('#ch-mute-q, #ch-adv')) pane.classList.add('is-dirty');
  });
  document.addEventListener('change', e => {
    const pane = e.target.closest('.dock-pane');
    if (pane && e.target.closest('.dock-form') && !e.target.matches('#ch-mute-q, #ch-adv')) pane.classList.add('is-dirty');
  });
  document.addEventListener('submit', e => {
    const f = e.target.closest('.dock .dock-form, .dock form.inline');
    if (!f) return;
    const b = (e.submitter && e.submitter.closest('.dock')) ? e.submitter
      : (f.id && document.querySelector(`[form="${f.id}"]`)) || f.querySelector('button:not([type="button"])');
    if (!b) return;
    setTimeout(() => {
      b.disabled = true;
      const s = document.createElement('i'); s.className = 'ch-spin'; b.appendChild(s);
    }, 0);
  });
  document.addEventListener('keydown', e => {
    const q = document.getElementById('ch-mute-q');
    if (e.key === '/' && q && q.offsetParent && !/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) { e.preventDefault(); q.focus(); }
  });
})();

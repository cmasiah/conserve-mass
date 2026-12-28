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
  document.addEventListener('input', (e) => { if (e.target.matches && e.target.matches('form[data-pj-names] input[name=name]')) paint(e.target); });
})();

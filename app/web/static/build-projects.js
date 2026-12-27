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
  document.addEventListener('input', (e) => { if (e.target.matches && e.target.matches('form[data-pj-names] input[name=name]')) paint(e.target); });
})();

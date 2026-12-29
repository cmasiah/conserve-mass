// The monthly copying reminder (partials/orchard_reminder.html): opens on page load and closes
// only by its button, which is remembered with the member's account for the calendar month.
(() => {
  const dlg = document.getElementById('or-reminder');
  if (!dlg || !dlg.showModal) return;
  const ok = document.getElementById('or-rem-ok');
  dlg.addEventListener('cancel', (e) => e.preventDefault());        // Esc does not acknowledge
  ok.addEventListener('click', () => {
    if (ok.disabled) return;
    ok.disabled = true;
    fetch('/reminder/ack', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                             body: JSON.stringify({ csrf: dlg.dataset.csrf }) }).catch(() => {}).then(() => dlg.close());
  });
  dlg.showModal();
  // Greyed out while the bar under it fills (WAIT ms): read first, then acknowledge.
  const WAIT = 4000;
  dlg.style.setProperty('--or-rem-wait', WAIT + 'ms');
  setTimeout(() => { ok.disabled = false; ok.classList.add('is-ready'); ok.focus(); }, WAIT);
})();

// Buttons that reach into the running EVE client (partials/ingame.html). The form is posted in
// place and the button says who got it, or that the game did not take it, for a moment.
(() => {
  document.addEventListener('submit', e => {
    const f = e.target.closest && e.target.closest('form[data-ig]');
    if (!f) return;
    e.preventDefault();
    const b = f.querySelector('button');
    if (!b || b.disabled) return;
    const was = b.textContent;
    b.disabled = true;
    const say = (text, ok) => {
      b.textContent = text;
      b.classList.toggle('ig-ok', ok);
      b.classList.toggle('ig-no', !ok);
      setTimeout(() => { b.textContent = was; b.disabled = false; b.classList.remove('ig-ok', 'ig-no'); }, 2600);
    };
    fetch(f.action, { method: 'POST', body: new FormData(f), headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' })
      .then(r => r.json().catch(() => ({ ok: false, error: 'No answer' })))
      .then(d => say(d.ok ? 'Sent to ' + d.to : (d.error || 'Not sent'), !!d.ok))
      .catch(() => say('Not sent', false));
  });
})();

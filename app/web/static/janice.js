/* "Create Janice link": sends the shopping list to our server, which asks Janice to keep it.
   The button turns into the link, with a copy button beside it. */
(() => {
  document.addEventListener('click', async e => {
    const b = e.target.closest('[data-janice]'); if (!b || b.disabled) return;
    const say = b.textContent; b.disabled = true; b.textContent = 'Asking Janice...';
    let got;
    try {
      const r = await fetch('/industry/build/janice', { method: 'POST', headers: { 'X-Requested-With': 'fetch' },
        body: new URLSearchParams({ csrf: b.dataset.csrf, text: b.dataset.janice }) });
      got = await r.json();
    } catch (_) { got = { error: 'Could not reach the app' }; }
    if (!got.url) { b.textContent = got.error || 'It did not work'; setTimeout(() => { b.textContent = say; b.disabled = false; }, 5000); return; }
    const box = document.createElement('span'); box.className = 'bw-jan';
    const a = document.createElement('a'); a.className = 'ore-chip ext-site'; a.href = got.url; a.target = '_blank'; a.rel = 'noopener'; a.textContent = 'Open Janice \u2197';
    const c = document.createElement('button'); c.type = 'button'; c.className = 'ore-chip'; c.dataset.copy = got.url; c.textContent = 'Copy link';
    box.append(a, c); b.replaceWith(box);
  });
})();

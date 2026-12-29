// The monthly copying reminder (partials/orchard_reminder.html): opens on page load and closes
// only by its button, which is remembered with the member's account for the calendar month.
// Its picture: one capital hull's blueprint (picked at random each time) turning out copies,
// a "+1" at each; after a few copies another hull takes its place.
(() => {
  const dlg = document.getElementById('or-reminder');
  if (!dlg || !dlg.showModal) return;
  const ok = document.getElementById('or-rem-ok');
  dlg.addEventListener('cancel', (e) => e.preventDefault());        // Esc does not acknowledge
  let timer = null;
  ok.addEventListener('click', () => {
    if (ok.disabled) return;
    ok.disabled = true;
    clearInterval(timer);
    fetch('/reminder/ack', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                             body: JSON.stringify({ csrf: dlg.dataset.csrf }) }).catch(() => {}).then(() => dlg.close());
  });
  dlg.showModal();
  // Greyed out while the bar under it fills (WAIT ms): read first, then acknowledge.
  const WAIT = 4000;
  dlg.style.setProperty('--or-rem-wait', WAIT + 'ms');
  setTimeout(() => { ok.disabled = false; ok.classList.add('is-ready'); ok.focus(); }, WAIT);

  // The numbers count up from zero as the reminder opens.
  if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
    dlg.querySelectorAll('.or-rem-stats b[data-count]').forEach((b) => {
      const to = Number(b.dataset.count) || 0, t0 = performance.now(), D = 1400;
      const step = (t) => {
        const k = Math.min(1, (t - t0) / D), v = Math.round(to * (1 - Math.pow(1 - k, 3)));
        b.textContent = v.toLocaleString('en-US');
        if (k < 1) requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    });
  }

  const art = document.getElementById('or-rem-art');
  if (!art) return;
  let hulls = [];
  try { hulls = JSON.parse(art.dataset.hulls || '[]'); } catch (e) {}
  if (!hulls.length) { art.hidden = true; return; }
  const bpo = document.getElementById('or-rem-bpo'), name = document.getElementById('or-rem-name');
  const stack = document.getElementById('or-rem-stack'), count = document.getElementById('or-rem-count');
  const src = (h, v) => '/img/types/' + h.id + '/' + v + '?size=128';
  const PER_HULL = 4, EVERY = 1300;          // copies of one hull before the next; ms between copies
  let hull = null, made = 0, total = 0;
  const pick = () => {
    let h;
    do { h = hulls[Math.floor(Math.random() * hulls.length)]; } while (hulls.length > 1 && h === hull);
    hull = h; made = 0;
    art.classList.remove('is-in'); void art.offsetWidth; art.classList.add('is-in');   // the original fades in again
    bpo.src = src(h, 'bp'); name.textContent = h.name;
    stack.querySelectorAll('.or-rem-copy').forEach((c) => c.classList.add('is-out'));
    setTimeout(() => stack.querySelectorAll('.or-rem-copy.is-out').forEach((c) => c.remove()), 450);
    new Image().src = src(h, 'bpc');          // ready before the first copy slides out
  };
  const copy = () => {
    if (made >= PER_HULL) pick();
    const c = document.createElement('img');
    c.className = 'or-rem-copy s' + made; c.alt = ''; c.width = 96; c.height = 96; c.src = src(hull, 'bpc');
    stack.appendChild(c);
    const plus = document.createElement('i');
    plus.className = 'or-rem-plus'; plus.textContent = '+1';
    stack.appendChild(plus);
    setTimeout(() => plus.remove(), 1200);
    made += 1; total += 1; count.textContent = String(total);
  };
  pick();
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) { copy(); return; }     // one still copy
  setTimeout(copy, 500);
  timer = setInterval(copy, EVERY);
})();

/* Long jobs (planning a route, a haul, a bulk tour): after a moment, a "working on it"
   card with a hamster on a wheel, a running clock and an ETA learned from the last few
   runs of the same action (kept in this browser). Buttons opt in with data-busy. */
(() => {
  const LINES = [
    'Feeding the hamsters…', 'Plotting jumps through the dark…', 'Asking the cyno alts to stand by…',
    'Counting isotopes, twice…', 'Measuring jump fatigue with a very small ruler…',
    'Folding cargo into ORE expanders…', 'Checking every system for a place to land…',
    'Bribing the stargates…', 'Hamsters at full sprint…', 'Almost there, probably…',
  ];
  const keyOf = action => 'cmass.wait.' + new URL(action, location.href).pathname.replace(/\d+/g, 'n');
  const store = {
    get(k) { try { return JSON.parse(localStorage.getItem(k)) || []; } catch (e) { return []; } },
    add(k, v) { try { const a = store.get(k).concat(v).slice(-5); localStorage.setItem(k, JSON.stringify(a)); } catch (e) { /* private */ } },
  };
  // The page after a planned action: record how long it took.
  try {
    const pend = JSON.parse(sessionStorage.getItem('cmass.wait.pending') || 'null');
    if (pend && Date.now() - pend.t0 < 30 * 60e3) store.add(pend.key, (Date.now() - pend.t0) / 1000);
    sessionStorage.removeItem('cmass.wait.pending');
  } catch (e) { /* private */ }

  const fmt = s => s < 60 ? Math.round(s) + 's' : Math.floor(s / 60) + 'm ' + String(Math.round(s % 60)).padStart(2, '0') + 's';
  function show(key, label) {
    const past = store.get(key);
    const eta = past.length ? past.reduce((a, b) => a + b, 0) / past.length : 0;
    const el = document.createElement('div');
    el.className = 'wait-veil';
    el.innerHTML = `<div class="wait-card" role="status" aria-live="polite">
      <div class="wheel"><span class="hamster">🐹</span></div>
      <div class="wait-txt"><strong>${label || 'Working on it'}</strong>
        <span class="wait-line">${LINES[0]}</span>
        <div class="wait-bar ${eta ? '' : 'indet'}"><span></span></div>
        <span class="wait-time small"></span></div></div>`;
    document.body.appendChild(el);
    requestAnimationFrame(() => el.classList.add('in'));
    const t0 = Date.now(), bar = el.querySelector('.wait-bar span'), time = el.querySelector('.wait-time'),
          line = el.querySelector('.wait-line');
    let i = 0;
    const tick = () => {
      const s = (Date.now() - t0) / 1000;
      if (eta) {
        bar.style.width = Math.min(96, 100 * s / eta) + '%';
        time.textContent = s < eta ? `${fmt(s)} · about ${fmt(eta - s)} left (last runs took ~${fmt(eta)})` : `${fmt(s)} · taking longer than last time`;
      } else time.textContent = `${fmt(s)} · the first run sets the estimate`;
    };
    tick();
    setInterval(tick, 500);
    setInterval(() => { i = (i + 1) % LINES.length; line.textContent = LINES[i]; }, 3200);
  }
  document.addEventListener('submit', e => {
    const f = e.target;
    const b = (e.submitter && e.submitter.dataset.busy !== undefined) ? e.submitter : f.querySelector('button[data-busy]');
    if (!b || e.defaultPrevented) return;
    const key = keyOf(f.getAttribute('action') || location.href);
    try { sessionStorage.setItem('cmass.wait.pending', JSON.stringify({ key, t0: Date.now() })); } catch (err) { /* private */ }
    setTimeout(() => show(key, b.dataset.busy), 700);
  });
})();

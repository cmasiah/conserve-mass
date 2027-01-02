/* Planets: the visit line on the timeline, and the ticks of a reset run.
   Both are set up again after the page's content is swapped in place (cmass:live). */
(() => {
  const isk = n => { const a = Math.abs(n), s = n < 0 ? '−' : ''; return s + (a >= 1e9 ? (a / 1e9).toFixed(2) + 'B' : a >= 1e6 ? (a / 1e6).toFixed(2) + 'M' : a >= 1e3 ? (a / 1e3).toFixed(1) + 'K' : a.toFixed(0)); };
  const say = ts => new Date(ts * 1000).toLocaleString(undefined, { weekday: 'short', hour: 'numeric', minute: '2-digit' });
  let visit = 24;                                        // kept while the page refreshes itself

  const timeline = () => {
    const box = document.getElementById('pt-tl'); if (!box) return;
    const lanes = JSON.parse(box.dataset.lanes), now = +box.dataset.now, slide = document.getElementById('pt-visit');
    box.querySelectorAll('[data-at]').forEach((t, i) => { if (i) t.textContent = say(+t.dataset.at); });
    const set = (id, text, cls) => { const el = document.getElementById(id); el.textContent = text; el.className = cls || ''; };
    const draw = () => {
      visit = +slide.value;
      const i = visit / 4;
      let ended = 0, stopped = 0, missed = 0, pad = 0, m3 = 0;
      for (const l of lanes) {
        if (l.ends !== null && l.ends <= visit) ended++;
        if (l.stop !== null && l.stop <= visit) stopped++;
        if (!l.isk.length) continue;
        missed += Math.max(0, l.best * visit - (l.isk[i] - l.isk[0]));
        pad += l.isk[i]; m3 += l.m3[i];
      }
      box.querySelector('.pt-lanes').style.setProperty('--at', visit / 96);
      set('pt-when', visit ? say(now + visit * 3600) : 'Now', 'warn');
      set('pt-ended', ended); set('pt-stopped', stopped, stopped ? 'neg' : 'pos');
      set('pt-missed', isk(missed), missed > 1e6 ? 'neg' : 'pos');
      set('pt-pad', isk(pad) + ' · ' + Math.round(m3).toLocaleString('en-US') + ' m³');
    };
    slide.value = visit; slide.addEventListener('input', draw); draw();
  };

  // A tick is kept in this browser with the time EVE last showed the planet: once the app has
  // read the planet again after your visit, the tick no longer fits and the row is open again.
  const KEY = 'pi-done';
  const kept = () => { try { return JSON.parse(localStorage.getItem(KEY) || '{}') || {}; } catch (_) { return {}; } };
  const keep = o => { try { localStorage.setItem(KEY, JSON.stringify(o)); } catch (_) { /* private mode */ } };
  const count = run => {
    const all = run.querySelectorAll('.pt-tick'), on = run.querySelectorAll('.pt-tick:checked').length;
    run.querySelector('.pt-done').textContent = on;
    run.querySelector('.pt-prog i').style.width = (all.length ? on * 100 / all.length : 0) + '%';
    all.forEach(t => run.querySelectorAll('[data-stop="' + t.dataset.key + '"]').forEach(tr => tr.classList.toggle('is-done', t.checked)));
  };
  const ticks = () => {
    const done = kept();
    document.querySelectorAll('.pt-run').forEach(run => {
      run.querySelectorAll('.pt-tick').forEach(t => { t.checked = done[t.dataset.key] === t.dataset.stamp; });
      count(run);
    });
  };
  document.addEventListener('change', e => {
    const t = e.target.closest && e.target.closest('.pt-tick'); if (!t) return;
    const done = kept();
    if (t.checked) done[t.dataset.key] = t.dataset.stamp; else delete done[t.dataset.key];
    keep(done); count(t.closest('.pt-run'));
  });
  // For sale or stockpile: saved without leaving the page; the lists and totals follow in place.
  let saving = Promise.resolve();
  document.addEventListener('submit', e => {
    const f = e.target.closest('form[data-pi-dest]'); if (!f || !window.oreSwap) return;
    e.preventDefault();
    const body = new URLSearchParams(new FormData(f));
    saving = saving.then(() => fetch(f.action, { method: 'POST', body, redirect: 'manual', headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' })).then(() => window.oreSwap()).catch(() => {});
  });
  const all = () => { timeline(); ticks(); };
  document.addEventListener('cmass:live', all);
  all();
})();

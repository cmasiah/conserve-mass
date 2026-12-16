// The order tracker: asks where the order stands every minute while the page is open, and
// moves the tracker on with a short animation when it has, like a delivery app.
(() => {
  const box = document.getElementById('hs-order');
  if (!box) return;
  const track = box.querySelector('.hs-track'), now = box.querySelector('[data-now]');
  const when = iso => {
    const t = Date.parse(iso || ''); if (!t) return '';
    const m = Math.max(0, Math.round((Date.now() - t) / 60000));
    return m < 1 ? 'just now' : m < 60 ? m + 'm ago' : m < 1440 ? Math.round(m / 60) + 'h ago' : Math.round(m / 1440) + 'd ago';
  };
  const paintTimes = () => track.querySelectorAll('[data-when]').forEach(s => { s.textContent = when(s.dataset.when); });

  function apply(d) {
    const items = [...track.children];
    const moved = String(d.at) !== box.dataset.at || (d.cancelled ? '1' : '') !== box.dataset.cancelled;
    items.forEach((li, i) => {
      li.classList.toggle('is-done', i < d.at || (d.done && i === items.length - 1));
      li.classList.toggle('is-now', i === d.at && !d.cancelled && !(d.done && i === items.length - 1));
      const s = li.querySelector('[data-when]'); if (s && d.times) s.dataset.when = d.times[i] || '';
    });
    track.classList.toggle('is-cancelled', !!d.cancelled);
    now.textContent = d.label;
    paintTimes();
    if (moved) {
      const li = items[Math.min(d.at, items.length - 1)];
      if (li) { li.classList.remove('just'); void li.offsetWidth; li.classList.add('just'); }
      box.dataset.at = String(d.at); box.dataset.cancelled = d.cancelled ? '1' : '';
    }
  }
  async function poll() {
    try {
      const r = await fetch('/order/' + encodeURIComponent(box.dataset.ref) + '.json', { credentials: 'same-origin', cache: 'no-store' });
      if (r.status === 401 || r.redirected) return;           // signed out: the next reload asks again
      if (r.ok) apply(await r.json());
    } catch (e) { /* offline for a moment */ }
  }
  paintTimes();
  setInterval(() => { if (!document.hidden) poll(); }, 60 * 1000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
})();

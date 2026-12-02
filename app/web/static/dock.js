// Side panel tabs, shared by Manufacturing and Materials: out for the first minute, then tucked
// behind the sidebar with a small nudge every few minutes so they're not forgotten. The pin
// keeps them out for good (remembered in this browser).
(() => {
  const KEY = 'cm.dockPin', root = document.documentElement;
  const tabs = () => document.querySelector('.dock-tabs');
  let pinned = false;
  try { pinned = localStorage.getItem(KEY) === '1'; } catch (e) { /* private mode */ }
  const paint = () => {
    root.classList.toggle('dock-pinned', pinned);
    document.querySelectorAll('[data-dock-pin]').forEach(b => {
      b.setAttribute('aria-pressed', pinned);
      b.title = pinned ? 'Let the button hide again' : 'Disable button hide';
    });
  };
  document.addEventListener('click', e => {
    if (!e.target.closest('[data-dock-pin]')) return;
    pinned = !pinned;
    try { localStorage.setItem(KEY, pinned ? '1' : '0'); } catch (err) { /* ignore */ }
    paint();
  });
  // Manufacturing swaps the page after a save: keep the pin's look and tip.
  new MutationObserver(() => { const b = document.querySelector('[data-dock-pin]'); if (b && b.getAttribute('aria-pressed') !== String(pinned)) paint(); })
    .observe(document.body, { childList: true, subtree: true });
  paint();
  const t = tabs(); if (!t) return;
  t.classList.add('peek-out');
  setTimeout(() => { const x = tabs(); if (x) x.classList.remove('peek-out'); }, 60000);
  setInterval(() => {
    const x = tabs(); if (!x || pinned || x.closest('.dock.open')) return;
    x.classList.remove('nudge'); void x.offsetWidth; x.classList.add('nudge');
  }, 180000);
})();

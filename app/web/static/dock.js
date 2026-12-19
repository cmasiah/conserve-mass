// The side pull-out ("dock"): one engine for EVERY page that has one (see partials/dock.html).
//  - a tab opens its pane; the same tab, the ✕, Esc or a click outside closes it
//  - the open pane and its scroll survive a page swap after a background save
//  - tabs: out for the first minute, then tucked behind the sidebar with a small nudge every
//    few minutes; the pin keeps them out for good (remembered in this browser, shared by all pages)
// Page extras listen for `dock:paint` and `dock:open` (detail.pane) on document.
(() => {
  const st = { open: false, pane: null, top: {} };
  const dock = () => document.getElementById('dock');
  const paint = () => {
    const d = dock(); if (!d) return;
    if (!st.pane) { const p = d.querySelector('.dock-pane'); st.pane = p ? p.dataset.paneId : null; }
    d.classList.toggle('open', st.open);
    d.dataset.pane = st.pane || '';
    d.querySelectorAll('.dock-pane').forEach(p => { p.hidden = p.dataset.paneId !== st.pane; });
    d.querySelectorAll('.dock-tab').forEach(t => {
      const on = st.open && t.dataset.dock === st.pane;
      t.classList.toggle('on', on); t.setAttribute('aria-expanded', on);
    });
    d.querySelectorAll('.dock-scroll').forEach((sc, i) => { if (st.top[i]) sc.scrollTop = st.top[i]; });
    document.dispatchEvent(new CustomEvent('dock:paint', { detail: st }));
  };
  const show = (pane, open) => {
    st.pane = pane || st.pane; st.open = open; paint();
    if (open) document.dispatchEvent(new CustomEvent('dock:open', { detail: { pane: st.pane } }));
  };
  document.addEventListener('click', e => {
    if (e.target.closest('[data-dock-close]')) { show(null, false); return; }
    const t = e.target.closest('[data-dock]');
    if (t) { show(t.dataset.dock, !(st.open && st.pane === t.dataset.dock)); return; }
    const d = dock();
    // A click that rebuilt its own button (a pager's Next/Prev) leaves the target off the page:
    // that was inside, not an outside click, so the drawer stays open.
    if (!e.target.isConnected) return;
    if (st.open && d && !d.contains(e.target) && !e.target.closest('dialog')) show(null, false);
  });
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && st.open) show(null, false); });
  document.addEventListener('scroll', e => {
    const sc = e.target.closest && e.target.closest('.dock-scroll');
    if (sc && dock()) st.top[[...dock().querySelectorAll('.dock-scroll')].indexOf(sc)] = sc.scrollTop;
  }, true);
  window.cmassDock = { show };
  // After a save a page swaps its content in place: paint the new dock the same way.
  let last = null;
  new MutationObserver(() => {
    const d = dock();
    if (d && d !== last) {
      last = d;
      d.classList.add('instant');          // a swapped-in dock appears already open: no slide, no re-animation
      paint();
      requestAnimationFrame(() => requestAnimationFrame(() => d.classList.remove('instant')));
    }
  })
    .observe(document.body, { childList: true, subtree: true });
  last = dock(); paint();
})();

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

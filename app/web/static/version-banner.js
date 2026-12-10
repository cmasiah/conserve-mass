/* "Update available" on every page: a slim bar at the top and a dot on Admin / badge on System.
   Asks the server (cached answer, no GitHub call) every 5 minutes and when the tab comes back,
   so a page left open still learns about a new build. The first time a version is seen the bar
   slides in, then tucks into a small tab; ✕ hides it until the next browser session. */
(() => {
  const bar = document.getElementById('ud-version'); if (!bar) return;
  const text = bar.querySelector('.ud-text'), form = bar.querySelector('.ud-form');
  let state = {}; try { state = JSON.parse(bar.dataset.state || '{}'); } catch (e) {}
  let timer = null;
  const store = (kind, k, v) => { try { const s = kind === 'l' ? localStorage : sessionStorage; if (v === undefined) return s.getItem(k); s.setItem(k, v); } catch (e) { return null; } };
  const tuck = () => { bar.classList.remove('in'); bar.classList.add('peek'); };
  const arm = () => { clearTimeout(timer); timer = setTimeout(tuck, 8000); };

  function render(first) {
    const on = !!state.update_available;
    document.querySelectorAll('[data-upd-badge]').forEach(b => { b.hidden = !on; });
    if (!on || (first && bar.dataset.suppress)) { bar.hidden = true; bar.classList.remove('in', 'peek'); return; }
    const key = 'upd:' + state.text;
    if (store('s', 'x:' + key)) { bar.hidden = true; return; }
    text.textContent = state.text;
    form.hidden = !state.can_update;
    const wasHidden = bar.hidden;
    bar.hidden = false;
    if (!wasHidden) return;
    if (store('l', 'seen:' + key)) { bar.classList.add('peek'); return; }
    store('l', 'seen:' + key, '1');
    requestAnimationFrame(() => setTimeout(() => { bar.classList.add('in'); arm(); }, 60));
  }

  bar.querySelector('.ud-peek').addEventListener('click', () => { bar.classList.remove('peek'); bar.classList.add('in'); arm(); });
  bar.addEventListener('mouseenter', () => clearTimeout(timer));
  bar.addEventListener('mouseleave', () => { if (bar.classList.contains('in')) arm(); });
  bar.querySelector('.ud-x').addEventListener('click', () => {
    store('s', 'x:upd:' + state.text, '1'); clearTimeout(timer);
    bar.classList.remove('in', 'peek'); setTimeout(() => { bar.hidden = true; }, 350);
  });

  async function poll() {
    try {
      const r = await fetch('/system/version.json', { credentials: 'same-origin', cache: 'no-store' });
      if (!r.ok) return;
      const d = await r.json();
      if (d.update_available !== state.update_available || d.text !== state.text || d.can_update !== state.can_update) { state = d; render(false); }
    } catch (e) { /* offline or restarting */ }
  }
  render(true);
  setInterval(() => { if (!document.hidden) poll(); }, 5 * 60 * 1000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
})();

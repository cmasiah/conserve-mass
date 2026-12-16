/* "Update available" on every page: a slim bar at the top and a dot on Admin / badge on System.
   Asks the server (cached answer, no GitHub call) every 5 minutes and when the tab comes back,
   so a page left open still learns about a new build. The first time a version is seen the bar
   slides in, then tucks into a small tab; ✕ hides it until the next browser session. */
(() => {
  const bar = document.getElementById('ud-version'); if (!bar) return;
  const text = bar.querySelector('.ud-text'), form = bar.querySelector('.ud-form');
  const more = bar.querySelector('.ud-more'), go = bar.querySelector('.ud-go');
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const ago = (iso) => {
    const t = Date.parse(iso || ''); if (!t) return '';
    const m = Math.max(0, Math.round((Date.now() - t) / 60000));
    return m < 60 ? m + 'm ago' : m < 1440 ? Math.round(m / 60) + 'h ago' : Math.round(m / 1440) + 'd ago';
  };
  // Details: what the update is, right here (no page to load).
  function fillMore() {
    if (!more) return;
    const upd = state.updater || '';
    more.innerHTML =
      `<div class="ud-row"><span>Running</span><b>${esc(state.current)}</b><span class="ud-arrow">→</span><b class="ud-new">${esc(state.latest || state.text)}</b></div>` +
      (state.message ? `<div class="ud-msg">${esc(state.message)}${state.published ? ` <i>${esc(ago(state.published))}</i>` : ''}</div>` : '') +
      `<div class="ud-row"><span>Host updater</span><b class="${upd === 'active' ? 'ud-ok' : 'ud-bad'}">${esc(upd || 'unknown')}</b>` +
      (state.pending ? '<span class="ud-note">an update is already running</span>' : (state.can_update ? '' : '<span class="ud-note">one-click update needs it running</span>')) + '</div>' +
      `<div class="ud-links"><a href="${esc(state.changes || '#')}" target="_blank" rel="noopener">Changes on GitHub ↗</a><a href="/system">System page</a></div>`;
  }
  if (go) go.addEventListener('click', (e) => {
    e.preventDefault(); e.stopPropagation();
    const open = more.hidden;
    // The bar keeps the size it had closed; the details wrap inside it.
    bar.style.width = open ? bar.getBoundingClientRect().width + 'px' : '';
    if (open) fillMore();
    more.hidden = !open; go.setAttribute('aria-expanded', open ? 'true' : 'false');
    bar.classList.toggle('has-more', open);
    clearTimeout(timer);
    if (!open) arm();
  });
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
    const asked = first && !!bar.dataset.open;          // Check now found it: open the bar, even if it was put away
    if (asked) { try { sessionStorage.removeItem('x:' + key); } catch (e) {} }
    if (store('s', 'x:' + key)) { bar.hidden = true; return; }
    text.textContent = state.text;
    form.hidden = !state.can_update;
    const wasHidden = bar.hidden;
    bar.hidden = false;
    if (!wasHidden) return;
    if (asked) { store('l', 'seen:' + key, '1'); requestAnimationFrame(() => setTimeout(() => { bar.classList.add('in'); arm(); }, 60)); return; }
    if (store('l', 'seen:' + key)) { bar.classList.add('peek'); return; }
    store('l', 'seen:' + key, '1');
    requestAnimationFrame(() => setTimeout(() => { bar.classList.add('in'); arm(); }, 60));
  }

  bar.querySelector('.ud-peek').addEventListener('click', () => { bar.classList.remove('peek'); bar.classList.add('in'); arm(); });
  bar.addEventListener('mouseenter', () => clearTimeout(timer));
  bar.addEventListener('mouseleave', () => { if (bar.classList.contains('in') && more.hidden) arm(); });
  bar.querySelector('.ud-x').addEventListener('click', () => {
    store('s', 'x:upd:' + state.text, '1'); clearTimeout(timer);
    bar.classList.remove('in', 'peek'); setTimeout(() => { bar.hidden = true; }, 350);
  });

  async function poll() {
    try {
      const r = await fetch('/system/version.json', { credentials: 'same-origin', cache: 'no-store' });
      if (!r.ok) return;
      const d = await r.json();
      const changed = d.update_available !== state.update_available || d.text !== state.text || d.can_update !== state.can_update;
      state = d;
      if (changed) render(false);
      if (more && !more.hidden) fillMore();
    } catch (e) { /* offline or restarting */ }
  }
  render(true);
  setInterval(() => { if (!document.hidden) poll(); }, 5 * 60 * 1000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
})();

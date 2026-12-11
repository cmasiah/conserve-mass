/* Small page-wide helpers.
   - Click to copy: any [data-clip] element copies its value when clicked and flashes
     "Copied" (codes, names). It looks clickable: dotted underline and a copy cursor.
   - Tabs: [data-tabs] buttons with data-tab="x" show the sibling [data-panel="x"] inside
     the nearest [data-tabset] (works for content loaded later, like the Command Center drawer). */
(() => {
  document.addEventListener('click', async (e) => {
    const c = e.target.closest('[data-clip]');
    if (c) {
      e.preventDefault(); e.stopPropagation();
      try { await navigator.clipboard.writeText(c.dataset.clip); } catch (_) {
        const t = document.createElement('textarea'); t.value = c.dataset.clip; document.body.appendChild(t);
        t.select(); try { document.execCommand('copy'); } catch (_) { /* no clipboard */ } t.remove();
      }
      c.classList.add('is-copied'); setTimeout(() => c.classList.remove('is-copied'), 1100);
      return;
    }
    const b = e.target.closest('[data-tabs] [data-tab]');
    if (b) {
      const set = b.closest('[data-tabset]'); if (!set) return;
      set.querySelectorAll('[data-tabs] [data-tab]').forEach((x) => x.setAttribute('aria-pressed', x === b ? 'true' : 'false'));
      set.querySelectorAll('[data-panel]').forEach((p) => { p.hidden = p.dataset.panel !== b.dataset.tab; });
      try { if (set.dataset.tabset) localStorage.setItem('tab:' + set.dataset.tabset, b.dataset.tab); } catch (_) { /* private mode */ }
    }
  }, true);
  // a tab set remembers the last tab picked
  const restore = (root) => root.querySelectorAll('[data-tabset]').forEach((set) => {
    let want = null; try { want = set.dataset.tabset && localStorage.getItem('tab:' + set.dataset.tabset); } catch (_) { /* */ }
    const b = want && set.querySelector(`[data-tabs] [data-tab="${want}"]`);
    if (b) b.click();
  });
  // a link to something inside a hidden tab opens that tab first
  const toHash = () => {
    let el = null; try { el = location.hash.length > 1 && document.getElementById(decodeURIComponent(location.hash.slice(1))); } catch (_) { /* */ }
    const panel = el && el.closest('[data-panel]'), set = panel && panel.closest('[data-tabset]');
    const b = set && set.querySelector(`[data-tabs] [data-tab="${panel.dataset.panel}"]`);
    if (b && panel.hidden) { b.click(); el.scrollIntoView({ block: 'start' }); }
  };
  window.addEventListener('hashchange', toHash);
  // "More" buttons: [data-more="id"] shows or hides that element
  document.addEventListener('click', (e) => {
    const b = e.target.closest && e.target.closest('[data-more]'); if (!b) return;
    const el = document.getElementById(b.dataset.more); if (!el) return;
    el.hidden = !el.hidden; b.setAttribute('aria-expanded', String(!el.hidden));
  });
  // Forms that save themselves: [data-autosave] posts on every change. With data-swap="sel" the
  // answer (HTML) replaces that element, so a card shows its new price; otherwise a "Saved" mark.
  document.addEventListener('change', async (e) => {
    const form = e.target.closest && e.target.closest('form[data-autosave]');
    if (!form || e.target.matches('[data-nosave]')) return;
    const mark = form.querySelector('[data-saved]');
    if (mark) { mark.textContent = 'Saving…'; mark.className = 'ui-saving'; }
    form.querySelectorAll('.hv-seg-b').forEach((l) => l.classList.toggle('on', !!l.querySelector('input:checked')));
    try {
      const r = await fetch(form.action, { method: 'POST', body: new FormData(form), credentials: 'same-origin',
        headers: { 'X-Requested-With': 'fetch', 'X-Autosave': '1' } });
      if (!r.ok) throw new Error(String(r.status));
      const swap = form.dataset.swap && document.querySelector(form.dataset.swap);
      if (swap) { swap.innerHTML = await r.text(); const m = swap.querySelector('[data-saved]'); if (m) { m.textContent = '✓ Saved'; m.className = 'ui-saved'; } return; }
      if (mark) { mark.textContent = '✓ Saved'; mark.className = 'ui-saved'; setTimeout(() => { if (mark.textContent === '✓ Saved') mark.textContent = ''; }, 2500); }
    } catch (_) {
      if (mark) { mark.textContent = 'Not saved, try again'; mark.className = 'ui-unsaved'; }
    }
  });
  restore(document);
  toHash();
  new MutationObserver((ms) => ms.forEach((m) => m.addedNodes.forEach((n) => { if (n.nodeType === 1) restore(n); })))
    .observe(document.body, { childList: true, subtree: true });
})();

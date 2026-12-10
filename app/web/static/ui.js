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
  restore(document);
  new MutationObserver((ms) => ms.forEach((m) => m.addedNodes.forEach((n) => { if (n.nodeType === 1) restore(n); })))
    .observe(document.body, { childList: true, subtree: true });
})();

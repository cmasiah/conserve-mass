/* Small page-wide helpers.
   - Click to copy: any [data-clip] element copies its value when clicked and flashes
     "Copied" (codes, names). It looks clickable: dotted underline and a copy cursor.
   - Tabs: [data-tabs] buttons with data-tab="x" show the sibling [data-panel="x"] inside
     the nearest [data-tabset] (works for content loaded later, like the Command Center drawer). */
// Shared by every page (loaded from base.html):
//   window.cmassCopy(text) -> Promise<bool>: copies with line breaks kept. The clipboard API
//     only exists on https or localhost; on a plain-http LAN address a hidden textarea and
//     execCommand('copy') do it instead. Never prompt().
//   window.cmassEsc(text): text made safe to put inside HTML.
window.cmassCopy = async (text) => {
  text = String(text == null ? '' : text);
  try { if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; } } catch (_) { /* fall back */ }
  const ta = document.createElement('textarea');
  ta.value = text; ta.setAttribute('readonly', ''); ta.style.position = 'fixed'; ta.style.opacity = '0'; ta.style.top = '0';
  document.body.appendChild(ta); ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
  ta.remove();
  return ok;
};
window.cmassEsc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// Small behaviours that used to be inline onclick / onsubmit / onchange / onerror attributes
// (the page's script policy no longer runs those): one listener each, for content loaded later too.
//   form[data-ask="Sure?"]                 asks before it submits
//   [data-open-dialog="id"]                opens that <dialog>; [data-close-dialog] closes its own
//   [data-clear-field="name"]              empties that field of its form
//   [data-fold-all="1|0"][data-fold-root]  opens or folds every group in that element
//   select/input[data-autosubmit]          submits its form when changed
//   input[data-toggle-class="c"][data-toggle-on=".sel"]  sets class c on the closest .sel while checked
//   img[data-img-broken="hide|remove|mark"] what a picture that fails to load does
//   form[data-confirm="Sure?"]             asks on the button itself: the first click turns it into
//                                          the question, a second click within 4s submits
//   form[data-unsaved]                     unsaved changes: an amber drop at the top (Save / Undo),
//                                          and Save / Discard / Stay before a link leaves the page
//   [data-pop="/url"]                      loads that page part into the ORE pop-up; [data-pop-close]
//                                          closes it; <div data-pop-auto="/url"> opens one on load
//   details[data-keep="name"]              stays as you left it (open or folded) in this browser
//   tbody[data-fold="name"]                a group of rows a click on [data-fold-b] folds; remembered when it has a name
//                                          tab: across a reload and an update in place
(() => {
  document.addEventListener('submit', (e) => {
    const f = e.target.closest && e.target.closest('form[data-confirm]');
    if (!f || f.dataset.asked) return;
    e.preventDefault(); e.stopImmediatePropagation();
    f.dataset.asked = '1';
    const b = f.querySelector('button'); if (!b) return;
    const old = b.textContent; b.textContent = f.dataset.confirm; b.classList.add('is-ask');
    setTimeout(() => { delete f.dataset.asked; b.textContent = old; b.classList.remove('is-ask'); }, 4000);
  }, true);
  let pop;
  const openPop = async (url) => {
    if (!pop) { pop = document.createElement('dialog'); pop.className = 'ore-hud ore-pop-dlg'; document.body.append(pop); }
    let html = '';
    try { const r = await fetch(url, { headers: { 'X-Pop': '1' } }); if (r.ok) html = await r.text(); } catch (_) { /* below */ }
    pop.innerHTML = html || '<div class="ore-pop"><span class="ore-empty">Could not load it.</span><div class="ore-pop-f"><button type="button" class="ore-chip" data-pop-close>Close</button></div></div>';
    if (window.cmassSortable) window.cmassSortable(pop);
    pop.dispatchEvent(new CustomEvent('pop:open', { bubbles: true }));
    if (!pop.open) pop.showModal();
  };
  document.addEventListener('click', (e) => {
    const b = e.target.closest && e.target.closest('[data-pop]');
    if (b) { e.preventDefault(); openPop(b.dataset.pop); return; }
    if (pop && (e.target === pop || e.target.closest('[data-pop-close]'))) pop.close();
  });
  const auto = document.querySelector('[data-pop-auto]');
  if (auto) openPop(auto.dataset.popAuto);
  document.addEventListener('submit', (e) => {
    const f = e.target.closest && e.target.closest('form[data-ask]');
    if (f && !window.confirm(f.dataset.ask)) { e.preventDefault(); e.stopImmediatePropagation(); }
  }, true);
  document.addEventListener('click', (e) => {
    let b;
    if ((b = e.target.closest('[data-open-dialog]'))) {
      const d = document.getElementById(b.dataset.openDialog); if (d && !d.open) d.showModal();
    } else if ((b = e.target.closest('[data-close-dialog]'))) {
      const d = b.closest('dialog'); if (d) d.close();
    } else if ((b = e.target.closest('[data-clear-field]'))) {
      const f = b.form && b.form.elements[b.dataset.clearField]; if (f) f.value = '';
    } else if ((b = e.target.closest('[data-fold-all]'))) {
      if (window.cmassFoldAll) window.cmassFoldAll(b.dataset.foldAll === '1', document.getElementById(b.dataset.foldRoot) || document);
    }
  });
  // Every pop-up closes on a click outside it: pressed and released on the dimmed page, not on
  // the box (so dragging a selection out of the box does not close it). <dialog data-keep> stays.
  let pressedOut = null;
  const outside = (e) => {
    const d = e.target;
    if (!(d instanceof HTMLDialogElement) || !d.open || d.hasAttribute('data-keep')) return null;
    const r = d.getBoundingClientRect();
    return (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) ? d : null;
  };
  document.addEventListener('mousedown', (e) => { pressedOut = outside(e); });
  document.addEventListener('click', (e) => { const d = outside(e); if (d && d === pressedOut) d.close(); pressedOut = null; });
  document.addEventListener('change', (e) => {
    const t = e.target;
    if (t.matches && t.matches('[data-autosubmit]') && t.form) t.form.submit();
    if (t.matches && t.matches('[data-toggle-class]')) {
      const host = t.closest(t.dataset.toggleOn || '*'); if (host) host.classList.toggle(t.dataset.toggleClass, t.checked);
    }
  });
  const broken = (img) => {
    const how = img.dataset.imgBroken; delete img.dataset.imgBroken;
    if (how === 'remove') img.remove();
    else if (how === 'mark') img.replaceWith(Object.assign(document.createElement('span'), { className: 'type-icon type-none', textContent: '?' }));
    else img.style.visibility = 'hidden';
  };
  document.addEventListener('error', (e) => {             // load errors don't bubble: listen while they go down
    const t = e.target; if (t && t.tagName === 'IMG' && t.dataset.imgBroken) broken(t);
  }, true);
  // Pictures that failed before this script loaded (it is deferred).
  document.querySelectorAll('img[data-img-broken]').forEach((img) => { if (img.complete && !img.naturalWidth) broken(img); });
})();

(() => {
  document.addEventListener('click', async (e) => {
    const c = e.target.closest('[data-clip]');
    if (c) {
      e.preventDefault(); e.stopPropagation();
      await window.cmassCopy(c.dataset.clip);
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

// Unsaved changes on a form[data-unsaved]: the amber drop at the top while it differs from what
// was loaded, and a choice before leaving. Code that flips inputs itself fires a "change" event.
(() => {
  const form = document.querySelector('form[data-unsaved]'); if (!form) return;
  const snap = () => new URLSearchParams(new FormData(form)).toString();
  let saved = snap(), leaving = false;
  // Saved on the way out: carry on to where you were going.
  try {
    const next = sessionStorage.getItem('cmass-after-save');
    if (next) { sessionStorage.removeItem('cmass-after-save'); if (next.startsWith('/')) { location.href = next; return; } }
  } catch (_) { /* storage off */ }
  const drop = document.createElement('div');
  drop.className = 'update-drop ud-unsaved'; drop.setAttribute('role', 'status');
  drop.innerHTML = '<span class="ud-icon">!</span><span>Unsaved changes</span>' +
    '<button type="button" class="ud-btn" data-save>Save</button><button type="button" class="ud-ghost" data-undo>Undo</button>';
  document.body.append(drop);
  const dirty = () => !leaving && snap() !== saved;
  const show = () => drop.classList.toggle('in', dirty());
  form.addEventListener('change', show); form.addEventListener('input', show);
  form.addEventListener('reset', () => setTimeout(show));
  form.addEventListener('submit', () => { leaving = true; drop.classList.remove('in'); });
  drop.querySelector('[data-save]').addEventListener('click', () => form.requestSubmit());
  drop.querySelector('[data-undo]').addEventListener('click', () => form.reset());
  window.addEventListener('beforeunload', (e) => { if (dirty()) { e.preventDefault(); e.returnValue = ''; } });
  let ask;
  document.addEventListener('click', (e) => {
    const a = e.target.closest && e.target.closest('a[href]');
    if (!a || !dirty() || a.target || a.hasAttribute('download') || e.ctrlKey || e.metaKey || e.shiftKey) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin || (url.pathname === location.pathname && url.hash)) return;
    e.preventDefault();
    if (!ask) {
      ask = document.createElement('dialog'); ask.className = 'leave-dlg';
      ask.innerHTML = '<b>Unsaved changes</b><span>Save them before you go?</span><div class="leave-acts">' +
        '<button type="button" class="ud-btn" data-v="save">Save</button><button type="button" data-v="discard">Discard</button>' +
        '<button type="button" data-v="stay">Stay</button></div>';
      document.body.append(ask);
    }
    ask.onclick = (ev) => {
      const v = ev.target.dataset && ev.target.dataset.v; if (!v && ev.target !== ask) return;
      ask.close();
      if (v === 'save') { try { sessionStorage.setItem('cmass-after-save', url.pathname + url.search + url.hash); } catch (_) { /* below */ } form.requestSubmit(); }
      else if (v === 'discard') { leaving = true; location.href = url.href; }
    };
    ask.showModal();
  }, true);
})();

// A fold that remembers: <details data-keep="name"> comes back open (or folded) the way it was
// left, so a save that reloads the page does not shut the drawer you were working in.
(() => {
  const key = (d) => 'keep:' + d.dataset.keep;
  const restore = (root) => (root || document).querySelectorAll('details[data-keep]').forEach((d) => {
    try { const v = sessionStorage.getItem(key(d)); if (v !== null) d.open = v === '1'; } catch (_) { /* private mode */ }
  });
  document.addEventListener('toggle', (e) => {
    const d = e.target;
    if (!d || d.tagName !== 'DETAILS' || !d.dataset.keep) return;
    try { sessionStorage.setItem(key(d), d.open ? '1' : '0'); } catch (_) { /* private mode */ }
  }, true);
  restore();
  document.addEventListener('cmass:live', (e) => restore(e.detail));
})();

// A group of table rows that folds under its heading (partials/build/fold.html), kept for the next visit.
(() => {
  const KEY = 'folds';
  const kept = () => { try { return JSON.parse(localStorage.getItem(KEY) || '{}') || {}; } catch (_) { return {}; } };
  const restore = (root) => { const k = kept(); (root || document).querySelectorAll('tbody[data-fold]').forEach((b) => { if (b.dataset.fold) b.classList.toggle('is-shut', !!k[b.dataset.fold]); }); };
  document.addEventListener('click', (e) => {
    const t = e.target.closest && e.target.closest('[data-fold-b]'); if (!t) return;
    const body = t.closest('tbody[data-fold]'), shut = body.classList.toggle('is-shut');
    const next = body.querySelector(shut ? '.pl-fh-t' : '.pl-fh-b'); if (next) next.focus({ preventScroll: true });
    if (!body.dataset.fold) return;
    const k = kept(); if (shut) k[body.dataset.fold] = 1; else delete k[body.dataset.fold];
    try { localStorage.setItem(KEY, JSON.stringify(k)); } catch (_) { /* private mode */ }
  });
  restore();
  document.addEventListener('cmass:live', (e) => restore(e.detail));
})();

// While a pop-up is open the page behind it stays put. A dialog that dims the page holds it still
// altogether (wheel, keys, scroll bar); over a side panel or a small pop-up the wheel moves only
// that, and stops at its top and bottom instead of carrying on to the page.
(() => {
  const h = document.documentElement;
  const POP = 'dialog[open], .dock-panel, .hv-drawer, .or-drawer, .or-shade, .dc-vars, .dc-prev, .sysac';
  let held = false;
  const hold = () => {
    const on = !!document.querySelector('dialog:modal'); if (on === held) return;
    held = on;
    const bar = on && window.innerWidth > h.clientWidth;     // keep the scroll bar's room, so nothing shifts
    h.style.overflow = on ? 'hidden' : ''; h.style.scrollbarGutter = bar ? 'stable' : '';
  };
  new MutationObserver(hold).observe(document, { subtree: true, attributes: true, attributeFilter: ['open'] });
  document.addEventListener('pointerdown', hold, true);      // a dialog taken off the page while open: let go
  document.addEventListener('cmass:live', hold);
  document.addEventListener('wheel', (e) => {
    hold();
    if (e.ctrlKey || e.defaultPrevented || !e.deltaY) return;
    const t = e.target instanceof Element ? e.target : null, pop = t && t.closest(POP); if (!pop) return;
    for (let n = t; n; n = n.parentElement) {
      const o = getComputedStyle(n).overflowY;
      if ((o === 'auto' || o === 'scroll') && (e.deltaY < 0 ? n.scrollTop > 0 : n.scrollTop + n.clientHeight < n.scrollHeight - 1)) return;
      if (n === pop) break;
    }
    e.preventDefault();
  }, { passive: false });
  hold();
})();

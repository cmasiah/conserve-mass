/* Industry › Manufacturing
   - Search to add: fuzzy search over everything buildable; picking an item fills in its
     ME / TE / runs per copy (capital hulls use the build's
     last setting).
   - Edits save in the background and the page content is swapped in place (no reload,
     no jump). */
(() => {
  const main = () => document.getElementById('mfg-main') || document.querySelector('main');

  // ---- search
  function wireSearch() {
    const q = document.getElementById('add-q');
    if (!q || q.dataset.wired) return;
    q.dataset.wired = '1';
    const list = document.getElementById('add-results');
    const type = document.getElementById('add-type');
    const go = document.getElementById('add-go');
    const me = document.getElementById('add-me'), te = document.getElementById('add-te');
    const runs = document.getElementById('add-runs');
    const hint = document.getElementById('add-hint');
    let timer = 0, items = [], active = -1, seq = 0;
    const esc = s => window.cmassEsc(s);
    const draw = () => {
      list.innerHTML = items.map((it, i) => `<li role="option" data-i="${i}" class="${i === active ? 'on' : ''}">
        <img src="/img/types/${it.type_id}/icon?size=32" width="20" height="20" alt="" data-img-broken="hide">
        <span>${esc(it.name)}</span><span class="small muted">${esc(it.group)}</span>
        ${it.t2 ? '<span class="pill small info">T2</span>' : ''}${it.capital ? '<span class="pill small warn">capital</span>' : ''}
        ${it.activity === 'reaction' ? '<span class="pill small">reaction</span>' : ''}</li>`).join('')
        || '<li class="none small muted">Nothing buildable matches.</li>';
      list.hidden = false;
    };
    const pick = async it => {
      clearTimeout(timer); seq++;                // a search still on its way must not reopen the list
      q.value = it.name; list.hidden = true; type.value = it.type_id;
      const r = await fetch(`/industry/manufacturing/defaults?type_id=${it.type_id}`, { credentials: 'same-origin' });
      const d = await r.json();
      me.value = d.me; te.value = d.te; runs.value = d.kind === 'capital' ? 1 : (d.max_runs || '');
      [me, te, runs].forEach(x => { x.disabled = d.kind === 'reaction'; });
      runs.disabled = d.kind === 'reaction' || d.kind === 'capital';
      hint.textContent = d.kind === 't2' ? `Tech II invented copy: ME ${d.me} / TE ${d.te}, ${d.max_runs} runs each.`
        : d.kind === 'capital' ? `Capital hull: one 1-run copy per hull (the game's limit). ME ${d.me} / TE ${d.te}; the next hull you add starts the same.`
        : d.kind === 'reaction' ? 'Reaction formula: runs are split by your reaction run limit.'
        : `Copy: up to ${d.max_runs} runs each.`;
      go.disabled = false;
      document.querySelector('#add-form input[name=units]').focus();
    };
    q.addEventListener('input', () => {
      clearTimeout(timer); type.value = ''; go.disabled = true;
      if (q.value.trim().length < 2) { list.hidden = true; return; }
      timer = setTimeout(async () => {
        const mine = ++seq;
        const r = await fetch(`/industry/manufacturing/search?q=${encodeURIComponent(q.value)}`, { credentials: 'same-origin' });
        if (mine !== seq) return;
        items = await r.json(); active = items.length ? 0 : -1; draw();
      }, 160);
    });
    // Back in the box after picking: the picked name is selected, so typing starts a new search.
    q.addEventListener('focus', () => { if (type.value) setTimeout(() => q.select()); });
    q.addEventListener('keydown', e => {
      if (list.hidden) return;
      if (e.key === 'ArrowDown') { active = Math.min(items.length - 1, active + 1); draw(); e.preventDefault(); }
      if (e.key === 'ArrowUp') { active = Math.max(0, active - 1); draw(); e.preventDefault(); }
      if (e.key === 'Enter' && active >= 0) { e.preventDefault(); pick(items[active]); }
      if (e.key === 'Escape') list.hidden = true;
    });
    list.addEventListener('mousedown', e => {
      const li = e.target.closest('li[data-i]');
      if (li) { e.preventDefault(); pick(items[+li.dataset.i]); }
    });
    q.addEventListener('blur', () => setTimeout(() => { list.hidden = true; }, 150));
  }

  // ---- saves in the background, then the page content is swapped in place
  // Someone is typing, or answering a box: a refresh nobody asked for waits.
  const busy = () => {
    const m = main(), el = document.activeElement;
    return !!m && (!!m.querySelector('dialog[open]')
      || (m.contains(el) && el.matches('input, textarea, select')));
  };
  // quiet: the page's own refresh (prices landed). Gives way to typing; false = not done yet.
  async function refresh(quiet = false) {
    if (quiet && busy()) return false;
    const open = [...document.querySelectorAll('#tree details.tn[open]')].map(d => d.dataset.k);
    const openIds = [...document.querySelectorAll('#mfg-main details[id][open]')].map(d => d.id);
    const drawers = [...document.querySelectorAll('#mfg-main .drawer:not([hidden])')].map(d => d.id);
    const grpOpen = [...document.querySelectorAll('#steps tbody.grp.open .grp-row td:first-child')].map(td => td.dataset.v);
    const r = await fetch(location.href, { credentials: 'same-origin' });
    if (!r.ok) throw new Error(r.status);
    const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
    if (quiet && busy()) return false;           // typing began while the page was on its way
    const y = window.scrollY;
    const a = main(), b = doc.getElementById('mfg-main') || doc.querySelector('main');
    // Hold the page height while the content is swapped, so the view can't be clamped to the top.
    if (a) a.style.minHeight = a.offsetHeight + 'px';
    // An item being added stays as it is, with what was typed or picked.
    const adding = document.getElementById('add-form'), addQ = document.getElementById('add-q');
    const keep = adding && addQ && addQ.value ? adding : null;
    const had = keep && keep.contains(document.activeElement) ? document.activeElement : null;
    if (a && b) a.replaceChildren(...b.childNodes);        // the parsed nodes themselves: no second parse
    const blank = keep && document.getElementById('add-form');
    if (blank) { blank.replaceWith(keep); if (had) had.focus({ preventScroll: true }); }
    if (window.cmassSortable) window.cmassSortable(a);
    if (window.cmassGroups) window.cmassGroups(a);
    if (window.cmassFolds) window.cmassFolds(a);
    if (window.cmassPlanGroups) window.cmassPlanGroups(a);
    document.querySelectorAll('#steps tbody.grp').forEach(tb => {
      const td = tb.querySelector('.grp-row td:first-child');
      if (td && grpOpen.includes(td.dataset.v)) tb.classList.add('open');
    });
    keyTree();
    if (window.cmassChain) window.cmassChain.restore();
    document.querySelectorAll('#tree details.tn').forEach(d => { if (open.includes(d.dataset.k)) d.open = true; });
    openIds.forEach(id => { const d = document.getElementById(id); if (d) d.open = true; });
    drawers.forEach(id => { const d = document.getElementById(id); if (d) d.hidden = false; });
    autoShow();
    wireSearch();
    restoreFilters();
    window.scrollTo(0, y);
    if (a) requestAnimationFrame(() => { a.style.minHeight = ''; window.scrollTo(0, y); });
    return true;
  }
  document.addEventListener('submit', async e => {
    const f = e.target;
    if (!f.classList.contains('auto')) return;
    e.preventDefault();
    const body = new FormData(f);
    if (e.submitter && e.submitter.name) body.set(e.submitter.name, e.submitter.value);
    f.classList.add('saving');
    try {
      const r = await fetch(f.action, { method: 'POST', body, credentials: 'same-origin',
                                        headers: { 'X-Requested-With': 'fetch' } });
      if (!r.ok) throw new Error(r.status);
    } catch (err) {                              // not saved: send it the plain way, with the button pressed
      if (e.submitter && e.submitter.name) {
        const h = document.createElement('input');
        h.type = 'hidden'; h.name = e.submitter.name; h.value = e.submitter.value; f.append(h);
      }
      f.submit(); return;
    }
    // Saved: never send it a second time, whatever happens to the refresh.
    try { await refresh(); } catch (err) { console.error(err); location.reload(); }
    priceTries = 0; waitForPrices();              // what was just added may need prices of its own
  });
  document.addEventListener('change', e => {
    const f = e.target.form;
    if (f && f.classList.contains('auto') && e.target.type !== 'submit') f.requestSubmit();
  });

  // ---- tree: keys for keeping open state, expand / collapse all
  function keyTree() {
    document.querySelectorAll('#tree details.tn').forEach((d, i) => { d.dataset.k = i; });
  }
  document.addEventListener('click', e => {
    const b = e.target.closest('[data-tree]');
    if (b) document.querySelectorAll('#tree details.tn').forEach(d => { d.open = b.dataset.tree === 'open'; });
    const o = e.target.closest('[data-open]');
    if (o) document.getElementById(o.dataset.open).showModal();
    const c = e.target.closest('[data-close]');
    if (c) c.closest('dialog').close();
    const cp = e.target.closest('[data-copy]');
    if (cp) {
      e.stopPropagation();
      copyText(cp.dataset.copy).then(ok => {
        const t = cp.textContent;
        cp.textContent = ok ? '✓ copied' : 'copy failed';
        cp.classList.toggle('copied', ok);
        setTimeout(() => { cp.textContent = t; cp.classList.remove('copied'); }, 1600);
      });
      return;
    }
    const go = e.target.closest('[data-go]');
    if (go) { goTo(go.dataset.go); return; }
    const a = e.target.closest('a[href^="#"]');
    if (a && a.getAttribute('href').length > 1 && document.getElementById(a.getAttribute('href').slice(1))) {
      e.preventDefault(); goTo(a.getAttribute('href').slice(1));
    }
    const gb = e.target.closest('[data-grp]');
    if (gb) document.querySelectorAll('#steps tbody.grp').forEach(tb => {
      if (tb.querySelector('.grp-item')) tb.classList.toggle('open', gb.dataset.grp === 'open');
    });
    const dr = e.target.closest('[data-drawer]');
    if (dr) { const d = document.getElementById(dr.dataset.drawer); if (d) d.hidden = !d.hidden; }
    const dc = e.target.closest('[data-drawer-close]');
    if (dc) dc.closest('.drawer').hidden = true;
    // A click anywhere outside an open side window closes it.
    if (!dr && !dc && !e.target.closest('.drawer')) document.querySelectorAll('.drawer:not([hidden])').forEach(d => { d.hidden = true; });
  });

  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    document.querySelectorAll('.drawer:not([hidden])').forEach(d => { d.hidden = true; });
  });

  // ---- table filters (materials: to buy / covered; blueprints: need copies / covered)
  const filters = { buy: 'buy', bp: 'need' };     // defaults: what to buy, copies you need
  function applyFilter(attr, value) {
    filters[attr] = value;
    document.querySelectorAll(`tr[data-${attr}]`).forEach(tr => {
      tr.hidden = value !== 'all' && tr.dataset[attr] !== value;
    });
    // Materials: each view shows its own columns (Covered has no buying columns).
    if (attr === 'buy') document.querySelectorAll('.buy-table').forEach(t => {
      t.classList.toggle('view-buy', value === 'buy');
      t.classList.toggle('view-build', value === 'build');
      t.classList.toggle('view-stock', value === 'stock');
    });
  }
  function restoreFilters() {
    for (const [attr, value] of Object.entries(filters)) {
      const key = attr === 'buy' ? 'buyfilter' : 'bpfilter';
      document.querySelectorAll(`[data-${key}]`).forEach(b => b.classList.toggle('on', b.dataset[key] === value));
      applyFilter(attr, value);
    }
  }
  document.addEventListener('click', e => {
    const b = e.target.closest('[data-buyfilter], [data-bpfilter]');
    if (!b) return;
    const attr = b.dataset.buyfilter ? 'buy' : 'bp';
    b.parentElement.querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b));
    applyFilter(attr, b.dataset.buyfilter || b.dataset.bpfilter);
  });
  restoreFilters();

  // ---- Prices being fetched in the background: ask (a tiny request) whether they have landed,
  // and redraw the page once when they have. Never a redraw on a timer.
  let priceTries = 0, priceWait = null;
  function waitForPrices() {
    const m = document.getElementById('mfg-main');
    if (!m || !m.dataset.pricing || priceTries >= 3 || priceWait) return;
    priceTries += 1;
    let asked = 0;
    const landed = async () => {
      try {
        const r = await fetch('/industry/manufacturing/pricing', { credentials: 'same-origin' });
        return !r.ok || !(await r.json()).busy;
      } catch (e) { return false; }
    };
    const go = async () => {
      priceWait = null;
      asked += 1;
      if (asked <= 60 && !(await landed())) { priceWait = setTimeout(go, 2500); return; }   // up to ~2.5 minutes
      let done = true;
      try { done = await refresh(true); } catch (e) { console.error(e); }
      if (done) waitForPrices(); else priceWait = setTimeout(go, 2000);                      // typing: after it
    };
    priceWait = setTimeout(go, 2500);
  }

  keyTree();
  wireSearch();
  waitForPrices();
})();

// A dialog that asks on arrival (the hull price prompt).
function autoShow() {
  document.querySelectorAll('dialog[data-autoshow]').forEach(d => { if (!d.open) { try { d.showModal(); } catch (e) { /* not connected */ } } });
}
autoShow();


// Copy text with its line breaks: the clipboard API on https, else a hidden textarea
// (works on plain-http LAN addresses too). Resolves true when copied.
async function copyText(text) {
  return window.cmassCopy(text);              // ui.js: the clipboard API, or a hidden textarea on plain http
}

// Jump to a section: open the group it's folded into, then scroll to it.
function goTo(id) {
  const el = document.getElementById(id);
  if (!el) return;
  for (let d = el.closest('details'); d; d = d.parentElement && d.parentElement.closest('details')) d.open = true;
  if (el.tagName === 'DETAILS') el.open = true;
  requestAnimationFrame(() => el.scrollIntoView({ behavior: 'smooth', block: 'start' }));
  history.replaceState(null, '', '#' + id);
}
document.addEventListener('keydown', e => {
  const go = e.target.closest && e.target.closest('[data-go]');
  if (go && (e.key === 'Enter' || e.key === ' ') && !e.target.closest('button')) { e.preventDefault(); goTo(go.dataset.go); }
});

// Groups (Materials, Production, Money) remember being open; arriving with #section opens it.
(() => {
  const KEY = 'cmass.mfg.groups';
  let open = {};
  try { open = JSON.parse(localStorage.getItem(KEY)) || {}; } catch (e) { open = {}; }
  // A new build starts at the top with every group folded.
  const url = new URL(location.href);
  if (url.searchParams.get('fresh')) {
    open = {};
    try { localStorage.removeItem(KEY); } catch (e) { /* private mode */ }
    document.querySelectorAll('details.mgroup').forEach(d => { d.open = false; });
    url.searchParams.delete('fresh');
    history.replaceState(null, '', url.pathname + url.search);
    window.scrollTo(0, 0);
  }
  const apply = () => document.querySelectorAll('details.mgroup').forEach(d => { if (open[d.id]) d.open = true; });
  apply();
  document.addEventListener('toggle', e => {
    const d = e.target;
    if (!d.matches || !d.matches('details.mgroup')) return;
    open[d.id] = d.open;
    try { localStorage.setItem(KEY, JSON.stringify(open)); } catch (err) { /* private mode */ }
  }, true);
  if (location.hash.length > 1) setTimeout(() => goTo(location.hash.slice(1)), 50);
})();

// ME / TE steppers: arrows, the mouse wheel and typing; TE moves in steps of 2 and an
// odd number rounds down (15 -> 14). A change saves the row like any other edit.
function stepNorm(inp, v) {
  const step = +inp.dataset.step || 1, min = +inp.dataset.min || 0, max = +(inp.dataset.max || 1e9);
  v = Math.max(min, Math.min(max, Math.floor(+v || 0)));
  return v - (v - min) % step;
}
function stepBy(inp, dir) {
  const next = stepNorm(inp, (+inp.value || 0) + dir * (+inp.dataset.step || 1));
  if (String(next) === inp.value) return;
  inp.value = next;
  inp.dispatchEvent(new Event('change', { bubbles: true }));
}
document.addEventListener('click', e => {
  const b = e.target.closest('.stepper .st-up, .stepper .st-dn');
  if (!b) return;
  e.preventDefault();
  stepBy(b.closest('.stepper').querySelector('input'), b.classList.contains('st-up') ? 1 : -1);
});
document.addEventListener('wheel', e => {
  const inp = e.target.closest && e.target.closest('.stepper');
  if (!inp) return;
  e.preventDefault();
  stepBy(inp.querySelector('input'), e.deltaY < 0 ? 1 : -1);
}, { passive: false });
document.addEventListener('change', e => {
  const inp = e.target;
  if (inp.matches && inp.matches('.stepper input')) {
    const v = String(stepNorm(inp, inp.value));
    if (v !== inp.value) inp.value = v;
  }
}, true);

// Back to the top: a small floating button once the page is scrolled down.
(() => {
  const b = document.createElement('button');
  b.type = 'button'; b.className = 'to-top'; b.textContent = '↑ Top'; b.title = 'Back to the top';
  b.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
  document.body.appendChild(b);
  const show = () => b.classList.toggle('show', window.scrollY > 600);
  window.addEventListener('scroll', show, { passive: true });
  show();
})();

// Projects pane: the search box filters the list. The dock itself (open, close, tabs, pin) is
// dock.js, shared by every page; this only reacts to its events.
(() => {
  let q = '';
  const filter = () => {
    const d = document.getElementById('dock'); if (!d) return;
    const t = q.trim().toLowerCase();
    let shown = 0;
    d.querySelectorAll('.proj-item').forEach(it => {
      const hit = !t || (it.dataset.q || '').includes(t);
      it.hidden = !hit; if (hit) shown++;
    });
    const none = d.querySelector('#dock-none'); if (none) none.hidden = shown > 0;
  };
  document.addEventListener('input', e => { if (e.target.id === 'dock-q') { q = e.target.value; filter(); } });
  document.addEventListener('dock:paint', () => {
    const i = document.getElementById('dock-q'); if (i && i.value !== q) i.value = q;
    filter();
  });
  document.addEventListener('dock:open', e => {
    const i = document.getElementById('dock-q');
    if (e.detail.pane === 'projects' && i && !matchMedia('(pointer: coarse)').matches) i.focus({ preventScroll: true });
  });
})();

// Pop-up boxes (any <details class="pop">: price, BPC cost, place picker...)
// and dialogs close with Esc or a click anywhere outside them; opening one closes the
// others. New pop-ups only need the "pop" class.
(() => {
  const closeAll = except => document.querySelectorAll('details.pop[open]').forEach(d => {
    if (!except || !d.contains(except)) d.open = false;
  });
  document.addEventListener('click', e => {
    if (e.target.closest('dialog')) {
      const dlg = e.target.closest('dialog');
      if (e.target === dlg) {                       // the backdrop, outside the box
        const r = dlg.getBoundingClientRect();
        if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) dlg.close();
      }
      return;
    }
    closeAll(e.target);
  });
  document.addEventListener('toggle', e => {
    if (e.target.matches && e.target.matches('details.pop') && e.target.open) closeAll(e.target);
  }, true);
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      const open = document.querySelectorAll('details.pop[open]');
      open.forEach(d => { d.open = false; });
      if (open.length && document.activeElement && document.activeElement.blur) document.activeElement.blur();
    }
  });
})();

// ESI & Stockpile bar: fills on its own, and asks the server every minute how old the
// data is, so it drops back to empty when a refresh lands (no page reload needed).
(() => {
  let age0 = null, t0 = Date.now();
  const bar = () => document.getElementById('fresh-bar');
  const draw = () => {
    const b = bar();
    if (!b) return;
    if (age0 === null) { if (b.dataset.age === undefined || b.classList.contains('none')) return; age0 = +b.dataset.age; t0 = Date.now(); }
    const period = +b.dataset.period || 3600, a = age0 + (Date.now() - t0) / 1000, f = a / period;
    const fill = b.querySelector('.fb-fill'), age = b.querySelector('.fb-age');
    if (fill) {
      fill.style.setProperty('--p', Math.min(f, 1) * 100);
      fill.style.setProperty('--g', Math.min(1, Math.max(0, (f - 55 / 60) / (5 / 60))));
    }
    if (age) age.textContent = Math.floor(a / 60) + 'm';
  };
  const poll = async () => {
    try {
      const r = await fetch('/industry/manufacturing/freshness', { credentials: 'same-origin' });
      if (!r.ok) return;
      const d = await r.json();
      const b = bar();
      if (d.age === null || !b) return;
      age0 = d.age; t0 = Date.now();
      b.classList.remove('ok', 'warn', 'bad', 'none'); b.classList.add(d.state);
      if (!b.querySelector('.fb-age')) {
        const l = b.querySelector('.fb-label');
        if (l) { const s = document.createElement('span'); s.className = 'muted fb-age'; l.append(' ', s); }
      }
      draw();
    } catch (e) { /* offline: keep counting */ }
  };
  setInterval(draw, 10000);
  setInterval(poll, 60000);
})();

// 1× vs 2× check: worked out only when opened (it costs the build twice).
document.addEventListener('toggle', async e => {
  const d = e.target;
  if (!d.matches || !d.matches('details.scale-check') || !d.open || d.dataset.loaded) return;
  d.dataset.loaded = '1';
  try {
    const r = await fetch(d.dataset.src, { credentials: 'same-origin' });
    d.querySelector('.scale-body').innerHTML = r.ok ? await r.text() : 'Could not work it out.';
  } catch (err) { d.querySelector('.scale-body').textContent = 'Could not work it out.'; }
}, true);

// Fold a long table (Materials, Blueprints, Unrefined, Gas) and keep scrolling; folds are
// remembered. The button at the bottom of a group folds the whole group and goes back to
// its top, so the next group is right there.
(() => {
  const KEY = 'cmass.mfg.tblfold';
  let folded = {};
  try { folded = JSON.parse(localStorage.getItem(KEY)) || {}; } catch (e) { folded = {}; }
  const apply = () => document.querySelectorAll('[data-tbl-fold]').forEach(b => {
    const card = document.getElementById(b.dataset.tblFold);
    if (!card) return;
    const head = b.closest('.sec-head');
    if (head && head.firstElementChild !== b) head.prepend(b);       // at the start of the header
    if (head && card.dataset.foldSum && !head.querySelector('.fold-sum')) {
      const h3 = head.querySelector('h3');
      const s = document.createElement('span'); s.className = 'fold-sum'; s.textContent = (h3 ? '· ' : '') + card.dataset.foldSum;
      (h3 ? h3.after(s) : b.after(s));
    }
    const on = !!folded[b.dataset.tblFold];
    if (card.classList.contains('tbl-folded') !== on) card.classList.toggle('tbl-folded', on);
    const glyph = on ? '▸' : '▾';
    if (b.textContent !== glyph) b.textContent = glyph;        // only real changes: the observer below watches the DOM
    b.title = on ? 'Show this table' : 'Hide this table';
    b.setAttribute('aria-expanded', !on);
  });
  apply();
  new MutationObserver(apply).observe(document.body, { childList: true, subtree: true });
  document.addEventListener('click', e => {
    const b = e.target.closest('[data-tbl-fold]');
    if (b) {
      folded[b.dataset.tblFold] = !folded[b.dataset.tblFold];
      try { localStorage.setItem(KEY, JSON.stringify(folded)); } catch (err) { /* private mode */ }
      apply();
      return;
    }
    const g = e.target.closest('[data-fold-group]');
    if (g) {
      const d = document.getElementById(g.dataset.foldGroup);
      if (!d) return;
      d.open = false;
      d.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  });
})();


// Final products: a click on a tile opens that item with what it needs, one level at a time.
// Back goes up one level, and from the first one returns to the final products.
(() => {
  let trail = [];
  const q = id => document.getElementById(id);
  // The store holds each product's tile and, once each, what a kind of part needs (a block).
  // A path ("hull-part-composite") is walked block by block to the tile it names.
  function find(k) {
    const store = q('sc-store'); if (!store || !k) return null;
    const seg = k.split('-');
    const root = [...store.querySelectorAll('template[data-sc-root]')].find(t => t.dataset.scRoot === seg[0]);
    if (!root) return null;
    const block = b => (b === undefined ? null : store.querySelector(`template[data-sc-block="${b}"]`));
    let tile = root.content.firstElementChild, under = block(root.dataset.b);
    for (const s of seg.slice(1)) {
      const n = under && [...under.content.querySelectorAll('.sc-node')].find(x => x.dataset.t === s);
      if (!n) return null;
      tile = n.firstElementChild; under = block(n.dataset.b);
    }
    return { tile, under };
  }
  // The tile with what it needs under it, every part keyed by its own path.
  function build(k, hit) {
    const node = document.createElement('div');
    node.className = 'tr-node sc-node'; node.dataset.k = k;
    node.append(hit.tile.cloneNode(true));
    if (hit.under) {
      const kids = document.createElement('div'); kids.className = 'tr-kids';
      kids.append(hit.under.content.cloneNode(true));
      kids.querySelectorAll(':scope > .tr-kid > .sc-node').forEach(n => {
        n.dataset.k = `${k}-${n.dataset.t}`;
        const a = n.querySelector(':scope > .fp > a.fp-main[data-chain]');
        if (a) a.dataset.chain = n.dataset.k;
      });
      node.append(kids);
    }
    return node;
  }
  function paint() {
    const sec = q('finals'); if (!sec) return;
    const k = trail[trail.length - 1];
    const node = find(k);
    const on = !!node;
    if (!on) trail = [];
    sec.classList.toggle('in-chain', on);
    q('sc-view').hidden = !on; q('sc-view').innerHTML = '';
    sec.querySelector('.fp-list').hidden = on; q('fp-foot').hidden = on;
    sec.querySelector('[data-chain-back]').hidden = !on;
    sec.querySelector('[data-chain-top]').hidden = trail.length < 2;
    q('fp-title').textContent = on ? 'Supply chain drilldown' : 'Product Tree';
    if (on) {
      const copy = build(k, node);
      // The tile at the top of the view is the item being looked at: clicking it folds or unfolds
      // what is under it, at any depth. It never goes one level further down, so Back stays one step per level.
      const top = copy.querySelector(':scope > .fp > a.fp-main');
      if (top) { top.removeAttribute('data-chain'); top.setAttribute('data-fold', k); top.setAttribute('href', '#fold'); top.title = 'Fold or unfold what it needs'; }
      q('sc-view').append(copy);
    }
    applyFolds();
    layout();
  }
  // Parts wrap into balanced rows that fit the pane (no sideways scrolling); every row joins the one trunk.
  const CELL = 224;                                       // a 212px tile plus its side padding
  function arrange(kids, avail) {
    const cells = kids._cells || (kids._cells = [...kids.querySelectorAll(':scope > .tr-kid, :scope > .tr-row > .tr-kid')]);
    const n = Math.max(1, Math.floor(avail / CELL));
    const rows = Math.ceil(cells.length / n), per = Math.ceil(cells.length / rows);
    if (kids.dataset.per === String(per) && kids.querySelector('.tr-row')) return trunk(kids);
    kids.dataset.per = per;
    const out = [];
    for (let i = 0; i < cells.length; i += per) {
      const row = document.createElement('div'); row.className = 'tr-row';
      row.append(...cells.slice(i, i + per)); out.push(row);
    }
    kids.replaceChildren(...out);
    trunk(kids);
  }
  // The centre trunk stops exactly at the top of the last row (whatever its height), so it
  // never runs on past the last tile it feeds.
  function trunk(kids) {
    const last = kids.lastElementChild;
    if (last) kids.style.setProperty('--last-row', last.getBoundingClientRect().height + 'px');
  }
  function layout() {
    const sec = q('finals'); if (!sec) return;
    const avail = sec.getBoundingClientRect().width - 40;
    if (avail < CELL) return;                              // folded away: nothing to measure yet
    sec.querySelectorAll('.fp-group > .tr-kids, #sc-view > .sc-node > .tr-kids').forEach(k => arrange(k, avail));
  }
  let ro = null;
  function bind() {
    if (ro) ro.disconnect();
    const sec = q('finals'); if (!sec || !window.ResizeObserver) return layout();
    ro = new ResizeObserver(layout); ro.observe(sec); layout();
  }
  // The top tile of a tree folds what is under it (or opens it again); the choice is remembered.
  const FOLD_KEY = 'cmass.mfg.folded';
  const folded = () => { try { return new Set(JSON.parse(localStorage.getItem(FOLD_KEY)) || []); } catch (e) { return new Set(); } };
  function applyFolds() {
    const set = folded();
    document.querySelectorAll('#finals .tr-node[data-k]').forEach(n => n.classList.toggle('is-folded', set.has(n.dataset.k)));
  }
  document.addEventListener('click', e => {
    const f = e.target.closest('#finals [data-fold]');   // the tree's own fold buttons, not the page's fold sections
    if (f) {
      e.preventDefault();
      const node = f.closest('.tr-node'), set = folded();
      if (!node) return;
      const on = node.classList.toggle('is-folded');
      (on ? set.add : set.delete).call(set, f.dataset.fold);
      try { localStorage.setItem(FOLD_KEY, JSON.stringify([...set])); } catch (err) { /* private mode */ }
      return;
    }
    const c = e.target.closest('[data-chain]');
    if (c) { e.preventDefault(); if (trail[trail.length - 1] === c.dataset.chain) return; trail.push(c.dataset.chain); paint(); const s = q('finals'); if (s) s.scrollIntoView({ block: 'nearest' }); return; }
    if (e.target.closest('[data-chain-back]')) { trail.pop(); paint(); }
    if (e.target.closest('[data-chain-top]')) { trail = []; paint(); }
  });
  window.cmassChain = { restore: () => { if (trail.length) paint(); applyFolds(); bind(); } };
  applyFolds();
  bind();
})();

// The little chevron at the table's top-left hides just the table (and its copy buttons), keeping the
// header and Extra line in view. Remembered.
(() => {
  const KEY = 'cmass.mfg.tableonly';
  let st = {};
  try { st = JSON.parse(localStorage.getItem(KEY)) || {}; } catch (e) { st = {}; }
  const apply = () => document.querySelectorAll('[data-table-fold]').forEach(b => {
    const card = document.getElementById(b.dataset.tableFold); if (!card) return;
    const on = !!st[b.dataset.tableFold];
    if (card.classList.contains('table-folded') !== on) card.classList.toggle('table-folded', on);
    const g = on ? '▸' : '▾';
    if (b.textContent !== g) { b.textContent = g; b.title = on ? 'Show the table' : 'Hide the table'; b.setAttribute('aria-expanded', !on); }
  });
  apply();
  new MutationObserver(apply).observe(document.body, { childList: true, subtree: true });
  document.addEventListener('click', e => {
    const b = e.target.closest('[data-table-fold]'); if (!b) return;
    st[b.dataset.tableFold] = !st[b.dataset.tableFold];
    try { localStorage.setItem(KEY, JSON.stringify(st)); } catch (err) { /* private mode */ }
    apply();
  });
})();

// Money › Costs: the card opens the cost breakdown; its Materials / Job fees lines open
// the matching tab. Esc or a click outside closes it (dialog rule above).
(() => {
  const open = tab => {
    let dlg = document.getElementById('cost-card');
    if (!dlg) {                                          // first time since the page was drawn: put it on the page
      const src = document.getElementById('cost-card-src');
      if (!src) return;
      src.after(src.content.cloneNode(true));
      dlg = document.getElementById('cost-card');
      if (!dlg) return;
      if (window.cmassSortable) window.cmassSortable(dlg);
    }
    const r = document.getElementById(tab === 'fee' ? 'cx-t-fee' : 'cx-t-mat');
    if (r) r.checked = true;
    document.querySelectorAll('details.pop[open]').forEach(d => { d.open = false; });
    if (!dlg.open) { try { dlg.showModal(); } catch (e) { return; } }
    dlg.scrollTop = 0;
  };
  document.addEventListener('click', e => {
    if (e.target.closest('[data-cost-close]')) { const d = e.target.closest('dialog'); if (d) d.close(); return; }
    const t = e.target.closest('[data-cost-open]');
    if (t && !t.closest('dialog')) open(t.dataset.costOpen);
  });
  document.addEventListener('keydown', e => {
    const card = e.target.closest && e.target.closest('.mc-open');
    if (card && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); open(card.dataset.costOpen); }
  });
})();

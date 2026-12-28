/* Industry › Assets: the Places tree.
   - Watch stars and pins save in the background; the tree is refreshed in place, so the
     page keeps its scroll position and whatever is open.
   - Filters (item kind, search, owner, watched only, a place in the tree) swap the item
     list in place instead of reloading the page.
   - Systems and structures remember being open or closed (this browser).
   - Expand all / Collapse all, and a search box that finds structures, divisions and
     containers. */
(() => {
  const tree = document.getElementById('places-tree');
  if (!tree) return;
  const panel = tree.closest('.places');
  const KEY = 'cmass.assets.open';
  let open = {};
  try { open = JSON.parse(localStorage.getItem(KEY)) || {}; } catch (e) {}
  const save = () => { try { localStorage.setItem(KEY, JSON.stringify(open)); } catch (e) {} };

  // ---- open / closed state
  const setSys = (sec, on, remember = true) => {
    sec.classList.toggle('closed', !on);
    sec.querySelector('.sys-toggle').setAttribute('aria-expanded', on);
    if (remember) open['s:' + sec.dataset.sys] = on;
  };
  const apply = () => {
    tree.querySelectorAll('.place-sys').forEach(sec => {
      const k = 's:' + sec.dataset.sys;
      setSys(sec, k in open ? open[k] : true, false);
    });
    tree.querySelectorAll('.place-site').forEach(d => {
      const k = 'p:' + d.dataset.site;
      if (k in open && !d.querySelector('a.sel')) d.open = open[k];
    });
  };
  tree.addEventListener('click', e => {
    const t = e.target.closest('.sys-toggle');
    if (!t) return;
    const sec = t.closest('.place-sys');
    setSys(sec, sec.classList.contains('closed'));
    save();
  });
  // <details> 'toggle' doesn't bubble: listen in the capture phase.
  tree.addEventListener('toggle', e => {
    if (searching) return;
    const d = e.target;
    if (d.classList && d.classList.contains('place-site')) { open['p:' + d.dataset.site] = d.open; save(); }
  }, true);
  panel.querySelectorAll('[data-tree]').forEach(b => b.addEventListener('click', () => {
    const on = b.dataset.tree === 'expand';
    tree.querySelectorAll('.place-sys').forEach(sec => setSys(sec, on));
    tree.querySelectorAll('.place-site').forEach(d => { d.open = on; open['p:' + d.dataset.site] = on; });
    save();
  }));

  // ---- search the tree (names of systems, structures, divisions, containers)
  const q = document.getElementById('place-q');
  let searching = false;
  const filter = () => {
    const needle = q.value.trim().toLowerCase();
    searching = !!needle;
    let any = false;
    tree.querySelectorAll('.place-sys').forEach(sec => {
      if (!needle) {
        sec.hidden = false;
        sec.querySelectorAll('.place-site, .place-owner, .place-cont').forEach(el => { el.hidden = false; });
        return;
      }
      const sysHit = sec.dataset.text.includes(needle);
      let secHit = sysHit;
      sec.querySelectorAll('.place-site').forEach(site => {
        const siteHit = sysHit || site.dataset.text.includes(needle);
        let rowHit = false;
        site.querySelectorAll('.place-owner, .place-cont').forEach(row => {
          const hit = siteHit || row.dataset.text.includes(needle);
          row.hidden = !hit;
          if (!siteHit && hit) rowHit = true;
        });
        // A container hit also shows the division / owner it sits under.
        if (rowHit) site.querySelectorAll('.place-cont:not([hidden])').forEach(c => {
          let p = c.previousElementSibling;
          while (p && !p.classList.contains('place-owner')) p = p.previousElementSibling;
          if (p) p.hidden = false;
        });
        site.hidden = !(siteHit || rowHit);
        if (rowHit || (siteHit && !sysHit)) site.open = true;
        if (!site.hidden) secHit = true;
      });
      sec.hidden = !secHit;
      if (secHit) setSys(sec, true, false);
      any = any || secHit;
    });
    const none = tree.querySelector('.place-none');
    if (none) none.hidden = !needle || any;
    if (!needle) apply();
  };
  q.addEventListener('input', filter);
  q.addEventListener('keydown', e => { if (e.key === 'Escape') { q.value = ''; filter(); } });

  // ---- stars and pins: save without leaving the page
  const onWatch = e => {
    const form = e.target;
    if (!form.matches('.watch-form, .pin-form')) return;
    e.preventDefault();
    send(form, form.querySelector('button'));
  };
  // The tree's stars and pins have no form of their own: one hidden form each is filled in
  // from the button's data and sent the same way.
  const onTreeClick = e => {
    const star = e.target.closest('button.star[data-w]'), pin = e.target.closest('button.pin[data-pin]');
    if (!star && !pin) return;
    e.preventDefault(); e.stopPropagation();          // a star in a <summary> must not fold the place
    const form = document.getElementById(star ? 'watch-go' : 'pin-go');
    if (!form) return;
    if (star) {
      const [kind, target, owner, division] = star.dataset.w.split('|');
      Object.entries({ kind, target, owner_id: owner, division: division || '', label: star.dataset.l || '' })
        .forEach(([k, v]) => { form.elements[k].value = v; });
    } else form.elements.system.value = pin.dataset.pin;
    send(form, star || pin);
  };
  const send = async (form, btn) => {
    btn.disabled = true;
    // Show it right away: the bar fills (or empties) while the change is saved.
    const row = btn.closest('.prow');
    if (row && btn.classList.contains('star')) {
      const on = !btn.classList.contains('on');
      row.classList.toggle('watched', on);
      btn.classList.toggle('on', on);
      btn.textContent = on ? '★' : '☆';
    }
    try {
      const r = await fetch(form.action, { method: 'POST', body: new FormData(form),
        headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' });
      if (!r.ok) throw new Error(r.status);
      await new Promise(res => setTimeout(res, 350));   // let the bar finish filling
      await refresh();
    } catch (err) {
      btn.disabled = false;
      form.submit();          // fall back to the normal way
    }
  };
  tree.addEventListener('submit', onWatch);
  tree.addEventListener('click', onTreeClick);
  panel.querySelector('.watched-strip')?.addEventListener('submit', onWatch);

  // Re-render the tree from the server (stars further down can change: "already
  // counted" marks, pin order) and put it back exactly as it was on screen.
  async function refresh() {
    const top = panel.scrollTop, winY = window.scrollY;
    const r = await fetch(location.href, { credentials: 'same-origin' });
    const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
    const fresh = doc.getElementById('places-tree');
    if (fresh) tree.innerHTML = fresh.innerHTML;
    // If the item list depends on watched places, swap it too.
    if (/[?&]watched=1/.test(location.search)) {
      const a = document.querySelector('.items'), b = doc.querySelector('.items');
      if (a && b) { a.querySelector('tbody').innerHTML = b.querySelector('tbody').innerHTML;
        a.querySelector('.scope').innerHTML = b.querySelector('.scope').innerHTML; }
    }
    const strip = document.querySelector('.watched-strip'), s2 = doc.querySelector('.watched-strip');
    if (strip && s2) strip.innerHTML = s2.innerHTML;
    const count = document.querySelector('.watch-count'), c2 = doc.querySelector('.watch-count');
    if (count && c2) count.textContent = c2.textContent;
    apply();
    if (q.value) filter();
    panel.scrollTop = top;
    window.scrollTo(0, winY);
  }

  // ---- filters: fetch the new list and swap it in, no page reload
  const layout = document.querySelector('.assets-layout');
  let items = layout.querySelector('.items');
  let seq = 0;
  async function go(url, push = true) {
    const mine = ++seq;
    const winY = window.scrollY, top = panel.scrollTop;
    const active = document.activeElement;
    const typing = active && active.name === 'q' && items.contains(active);
    const caret = typing ? active.selectionStart : null;
    items.classList.add('loading');
    try {
      const r = await fetch(url, { credentials: 'same-origin' });
      if (!r.ok) throw new Error(r.status);
      const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
      if (mine !== seq) return;              // a newer filter is on its way
      const ni = doc.querySelector('.assets-layout .items');
      const nt = doc.getElementById('places-tree');
      const nw = doc.querySelector('.who-form select');
      if (!ni) throw new Error('no list');
      items.innerHTML = ni.innerHTML;
      if (nt) tree.innerHTML = nt.innerHTML;
      const strip = document.querySelector('.watched-strip'), ns = doc.querySelector('.watched-strip');
      if (strip && ns) strip.innerHTML = ns.innerHTML;
      const w = document.querySelector('.who-form select');
      if (w && nw) w.value = nw.value;
      if (push) history.pushState(null, '', url); else history.replaceState(null, '', url);
      apply();
      if (q.value) filter();
      if (window.cmassSortable) window.cmassSortable(items);
      panel.scrollTop = top;
      window.scrollTo(0, winY);
      if (typing) {
        const i = items.querySelector('input[name=q]');
        if (i) { i.focus(); i.setSelectionRange(caret, caret); }
      }
    } catch (err) {
      location.href = url;                   // fall back to the normal way
    } finally {
      items.classList.remove('loading');
    }
  }
  const urlOf = form => '/industry/assets?' + new URLSearchParams(new FormData(form)).toString();
  layout.addEventListener('click', e => {
    const a = e.target.closest('a[href^="/industry/assets?"], a[href="/industry/assets"]');
    if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button) return;
    e.preventDefault();
    go(a.getAttribute('href'));
  });
  layout.addEventListener('submit', e => {
    const form = e.target;
    if (!form.matches('.items-filter, .who-form')) return;
    e.preventDefault();
    if (form.matches('.who-form')) {
      // Keep the item filters; change whose assets.
      const p = new URLSearchParams(location.search);
      p.set('who', form.querySelector('select').value);
      go('/industry/assets?' + p.toString());
    } else go(urlOf(form));
  });
  layout.addEventListener('change', e => {
    const f = e.target.form;
    if (f && (f.matches('.who-form') || (f.matches('.items-filter') && e.target.type === 'checkbox')))
      f.requestSubmit();
  });
  let typingTimer = 0;
  layout.addEventListener('input', e => {
    if (e.target.name !== 'q' || !e.target.form || !e.target.form.matches('.items-filter')) return;
    clearTimeout(typingTimer);
    typingTimer = setTimeout(() => go(urlOf(e.target.form), false), 350);
  });
  window.addEventListener('popstate', () => go(location.href, false));
  // Sync Now: reload the list and tree in place, keeping the filters.
  document.addEventListener('cmass:sync-done', e => { e.preventDefault(); go(location.href, false); });

  apply();
})();

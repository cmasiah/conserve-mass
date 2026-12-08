/* Sync Now, for every page that has the button (loaded once from base.html).
   - keeps the timer bars and the button's fill live;
   - on press: starts the sync, waits until the job has finished writing, then refreshes the
     page's data IN PLACE. The page itself never reloads.
   What gets refreshed: elements marked data-live="name" if the page has any; otherwise the
   whole <main>. A part you're typing in is skipped until the next press.
   A page with its own refresh logic listens for 'cmass:sync-done' and calls preventDefault().
   Pages whose script binds listeners to elements inside a refreshed part must delegate
   them (listen on document) or mark a smaller data-live region. */
(() => {
  if (window.__syncTimers) return; window.__syncTimers = true;
  const fmt = (ms) => {
    const s = Math.max(0, Math.round(ms / 1000)), h = Math.floor(s / 3600),
          m = Math.floor((s % 3600) / 60), r = s % 60;
    return h ? `in ${h}h ${m}m` : (m ? `in ${m}m ${String(r).padStart(2, '0')}s` : `in ${r}s`);
  };
  const tick = () => {
    const now = Date.now();
    document.querySelectorAll('.sync-timer').forEach((el) => {
      const end = +el.dataset.end, start = el.dataset.start ? +el.dataset.start : null;
      const left = el.querySelector('.sync-timer-left'), bar = el.querySelector('.meter > span');
      if (now >= end) {
        left.textContent = el.classList.contains('esi') ? 'now' : 'running…';
        bar.style.width = '100%'; el.classList.add('due');
        return;
      }
      left.textContent = fmt(end - now);
      if (start && end > start) bar.style.width = `${Math.min(100, (now - start) / (end - start) * 100)}%`;
    });
  };
  const fills = () => {
    const now = Date.now();
    document.querySelectorAll('.sync-fill[data-pulled]').forEach((b) => {
      const age = now - +b.dataset.pulled;
      const f = Math.min(1, age / +b.dataset.window);
      b.style.setProperty('--fill', f * 100 + '%');
      b.style.setProperty('--g', Math.min(1, Math.max(0, (f - 11 / 12) * 12)));
      b.classList.toggle('stale', age > 3600000);
    });
  };
  tick(); fills(); setInterval(() => { tick(); fills(); }, 1000);

  const rehook = (root) => {
    if (window.cmassFolds) window.cmassFolds(root);
    if (window.cmassSortable) window.cmassSortable(root);
    if (window.cmassGroups) window.cmassGroups(root);
    if (window.cmassPlanGroups) window.cmassPlanGroups(root);
  };
  const typingIn = (el) => {
    const a = document.activeElement;
    return !!(a && el.contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName));
  };
  // Update `old` to match `fresh` without replacing the element (its own listeners survive).
  const patch = (old, fresh) => {
    if (typingIn(old)) return;
    const open = old.classList.contains('fold') && old.classList.contains('open');
    const flipped = !!old.querySelector('#valflip.on');
    old.className = fresh.className;
    if (old.classList.contains('fold')) old.classList.toggle('open', open);
    old.innerHTML = fresh.innerHTML;
    if (flipped) { const f = old.querySelector('#valflip'); if (f) f.classList.add('on'); }
    rehook(old);
  };
  // The whole page body: leave the message banners and the layout's own scripts alone.
  const patchMain = (m, fm) => {
    const keep = (n) => n.nodeType !== 1 || n.matches('.update-drop, script');
    [...m.childNodes].filter((n) => !keep(n)).forEach((n) => n.remove());
    [...fm.childNodes].filter((n) => !keep(n)).forEach((n) => m.appendChild(document.importNode(n, true)));
    rehook(m);
  };
  const refresh = async () => {
    const r = await fetch(location.href, { credentials: 'same-origin', cache: 'no-store', headers: { 'X-Requested-With': 'fetch' } });
    const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
    // A page that refreshes itself (Assets) listens for this and calls preventDefault().
    const own = !document.dispatchEvent(new CustomEvent('cmass:sync-done', { cancelable: true }));
    const marked = doc.querySelectorAll('[data-live]');
    if (own) { /* the page handled it */ }
    else if (marked.length) {
      marked.forEach((fresh) => {
        const old = document.querySelector(`[data-live="${fresh.dataset.live}"]`);
        if (old) patch(old, fresh);
      });
    } else {
      const m = document.querySelector('main'), fm = doc.querySelector('main');
      if (m && fm && !m.querySelector('dialog[open]') && !typingIn(m)) patchMain(m, fm);
    }
    const olds = document.querySelectorAll('.sync-now'), news = doc.querySelectorAll('.sync-now');
    olds.forEach((o, i) => { if (news[i]) o.replaceWith(news[i]); });
    document.dispatchEvent(new CustomEvent('cmass:refreshed'));
  };

  // ---- automatic pulls --------------------------------------------------------------------
  // When a button's fill reaches the end ESI's cache is over and the scheduled check is about to
  // pull. Watch for that check to finish, then swap in the fresh buttons only (the page itself
  // is left alone): the fill starts again from empty and the button flashes green once.
  const seen = {};                       // group -> the last "finished" time we've shown
  const statusOf = async (g) => {
    const r = await fetch('/system/sync-status?group=' + g, { credentials: 'same-origin', cache: 'no-store' });
    return r.json();
  };
  const groupOf = (b) => b.dataset.group || 'contracts';
  const dueButtons = () => [...document.querySelectorAll('.sync-fill[data-pulled]')]
    .filter((b) => !b.disabled && Date.now() - +b.dataset.pulled >= +b.dataset.window);
  const swapButtons = async () => {
    const r = await fetch(location.href, { credentials: 'same-origin', cache: 'no-store', headers: { 'X-Requested-With': 'fetch' } });
    const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
    const olds = document.querySelectorAll('.sync-now'), news = doc.querySelectorAll('.sync-now');
    olds.forEach((o, i) => {
      if (!news[i]) return;
      const nb = document.importNode(news[i], true);
      o.replaceWith(nb);
      const b = nb.querySelector('.sync-fill');
      if (b && !b.classList.contains('stale')) { b.classList.add('synced'); setTimeout(() => b.classList.remove('synced'), 1500); }
    });
    tick(); fills();
    document.dispatchEvent(new CustomEvent('cmass:synced'));
  };
  let watching = false;
  const watch = async () => {
    if (watching || document.hidden) return;
    watching = true;
    try {
      for (const g of new Set(dueButtons().map(groupOf))) {
        const s = await statusOf(g);
        if (seen[g] === undefined) { seen[g] = s.done_ms; continue; }
        if (!s.running && s.done_ms > seen[g]) { seen[g] = s.done_ms; await swapButtons(); }
      }
    } catch (err) { /* keep the old buttons; try again */ }
    watching = false;
  };
  // Baseline for every group on the page, so a check that finishes later is noticed.
  new Set([...document.querySelectorAll('.sync-fill')].map(groupOf)).forEach((g) => {
    statusOf(g).then((s) => { if (seen[g] === undefined) seen[g] = s.done_ms; }).catch(() => {});
  });
  setInterval(watch, 8000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) watch(); });

  document.addEventListener('submit', async (e) => {
    const f = e.target.closest && e.target.closest('.sync-now form');
    if (!f || e.defaultPrevented) return;
    e.preventDefault();
    const btn = f.querySelector('button'); if (!btn || btn.disabled) return;
    const idx = [...document.querySelectorAll('.sync-fill')].indexOf(btn);
    const group = btn.dataset.group || (f.getAttribute('action').includes('/industry/') ? 'industry' : 'contracts');
    const status = async () => {
      const r = await fetch('/system/sync-status?group=' + group, { credentials: 'same-origin', cache: 'no-store' });
      return r.json();
    };
    let t0 = Date.now();
    try { t0 = (await status()).now_ms; } catch (err) { /* fall back to the local clock */ }
    btn.disabled = true; btn.classList.add('syncing'); btn.textContent = 'Syncing…';
    try { await fetch(f.action, { method: 'POST', body: new FormData(f), credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } }); }
    catch (err) { f.submit(); return; }
    const start = Date.now();
    const done = async () => {
      try { seen[group] = (await status()).done_ms; } catch (err) { /* the watcher catches up */ }
      try { await refresh(); } catch (err) { /* keep the old view; the next press tries again */ }
      const nb = document.querySelectorAll('.sync-fill')[idx] || btn;
      nb.disabled = false; nb.classList.remove('syncing');
      nb.classList.add('synced'); setTimeout(() => nb.classList.remove('synced'), 1500);
    };
    // Refresh only once the sync job has finished writing (not just when ESI answered).
    const poll = async () => {
      try {
        const s = await status();
        if (!s.running && s.done_ms >= t0) return done();
      } catch (err) { /* keep trying */ }
      if (Date.now() - start > 90000) return done();
      setTimeout(poll, 1500);
    };
    setTimeout(poll, 1500);
  });
})();

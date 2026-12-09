/* Invention Advisor: live recalculation, find-by-item, a Back trail and floating hover text.
   data-get -> what to load, data-target -> where, data-nav -> a new step you can go Back from
   (data-nav="replace" changes the current step instead). */
(() => {
  const form = document.getElementById('inv-form');
  const main = document.getElementById('inv-main');
  const crumb = document.getElementById('inv-crumb');
  const root = document.querySelector('.ore-hud');
  const seq = {};
  let leaving = false;
  window.addEventListener('pagehide', () => { leaving = true; });
  window.addEventListener('pageshow', () => { leaving = false; });                                   // one counter per target: a slow lookup doesn't block the rest

  // ---------- loading a panel
  async function load(url, targetSel) {
    const key = targetSel || '#inv-main';
    const n = (seq[key] = (seq[key] || 0) + 1);
    const el = document.querySelector(key);
    if (!el) return;
    const small = key !== '#inv-main';
    el.classList.add('is-loading');
    if (small) el.innerHTML = '<span class="inv-wait">Searching the nearest NPC markets…</span>';
    let html;
    try {
      // A dropped connection (a browser cancelling a request while the page settles, or the
      // app restarting) is retried quietly twice before anything is shown.
      for (let attempt = 0; ; attempt++) {
        try {
          const r = await fetch(url, { headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' });
          if (!r.ok && r.status >= 500 && attempt < 2) throw new TypeError('HTTP ' + r.status);
          if (!r.ok) throw new Error('HTTP ' + r.status);
          html = await r.text();
          break;
        } catch (e) {
          if (!(e instanceof TypeError) || attempt >= 2 || leaving) throw e;
          await new Promise(res => setTimeout(res, attempt ? 1500 : 500));
          if (n !== seq[key]) return;
        }
      }
    } catch (err) {
      if (n !== seq[key] || leaving) return;
      el.classList.remove('is-loading');
      el.innerHTML = '<span class="inv-err">Couldn’t load this (' + err.message + '). <button type="button" class="ore-preset small" data-retry>Try again</button></span>';
      const again = el.querySelector('[data-retry]');
      if (again) again.addEventListener('click', ev => { ev.stopPropagation(); load(url, key); });
      return;
    }
    if (n !== seq[key]) return;                     // a newer request for the same place is already running
    const doc = new DOMParser().parseFromString(html, 'text/html');
    doc.querySelectorAll('[data-oob]').forEach(o => {
      const t = document.querySelector(o.dataset.oob);
      if (t) {
        if (t.tagName === 'SELECT' && o.firstElementChild) t.replaceWith(o.firstElementChild);
        else t.innerHTML = o.innerHTML;
      }
      o.remove();
    });
    el.innerHTML = doc.body.innerHTML.trim() || (small ? '<span class="inv-err">Nothing came back.</span>' : '');
    el.classList.remove('is-loading');
    if (!small) afterMain(url);
  }

  // ---------- where you are, and Back
  const label = () => { const c = main.querySelector('[data-crumb]'); return c ? c.dataset.crumb : 'Invention'; };
  function afterMain(url) {
    const st = Object.assign({}, history.state || {}, { view: url, label: label() });
    history.replaceState(st, '', location.pathname + '?view=' + encodeURIComponent(url));
    paintCrumb();
    const name = new URL(url, location.origin).searchParams.get('name');
    document.querySelectorAll('.ore-presets > [data-nav]').forEach(b => {
      const bn = new URL(b.dataset.get, location.origin);
      b.setAttribute('aria-pressed', String(url.startsWith(bn.pathname) && (bn.searchParams.get('name') || '') === (name || '')));
    });
  }
  function paintCrumb() {
    const st = history.state || {};
    const trail = st.trail || [];
    crumb.innerHTML = '';
    if (trail.length) {
      const back = document.createElement('button');
      back.type = 'button'; back.className = 'ore-preset small inv-back';
      back.textContent = '← Back to ' + trail[trail.length - 1];
      back.addEventListener('click', () => history.back());
      crumb.appendChild(back);
    }
    trail.concat([st.label || label()]).forEach((t, i, all) => {
      const s = document.createElement('span');
      s.className = i === all.length - 1 ? 'inv-here' : 'inv-step';
      s.textContent = t; crumb.appendChild(s);
    });
  }
  function go(url, mode) {
    if (mode !== 'replace') {
      const st = history.state || {};
      const trail = (st.trail || []).concat([st.label || label()]).slice(-6);
      history.pushState({ view: url, trail }, '', location.pathname + '?view=' + encodeURIComponent(url));
    }
    load(url, '#inv-main');
    window.scrollTo({ top: main.getBoundingClientRect().top + window.scrollY - 120, behavior: 'smooth' });
  }
  window.addEventListener('popstate', e => { if (e.state && e.state.view) load(e.state.view, '#inv-main'); });

  // ---------- the form
  function fromForm(changed) {
    const p = new URLSearchParams(new FormData(form));
    for (const [k, v] of [...p]) if (v === '') p.delete(k);
    if (changed && changed.name === 'bp') {
      p.delete('target');                                      // its targets belonged to the old blueprint
      if (form.dataset.keepTarget) p.set('target', form.dataset.keepTarget);
    }
    delete form.dataset.keepTarget;
    const url = form.dataset.get + '?' + p.toString();
    const onCalc = (history.state && history.state.view || '').includes('/calc');
    go(url, onCalc ? 'replace' : 'push');
  }
  let timer;
  form.addEventListener('change', e => { if (e.target.id === 'inv-q') return; clearTimeout(timer); fromForm(e.target); });
  form.addEventListener('input', e => {
    if (e.target.tagName !== 'INPUT' || e.target.id === 'inv-q') return;
    clearTimeout(timer); timer = setTimeout(() => fromForm(e.target), 300);
  });
  form.addEventListener('submit', e => { e.preventDefault(); pick(); });

  // ---------- find by what you want to make
  const q = document.getElementById('inv-q');
  const index = JSON.parse((document.getElementById('inv-index-data') || {}).textContent || '[]');
  const byLabel = new Map(index.map(r => [r.label + (r.from ? ' · from ' + r.from : ''), r]));
  function pick() {
    const v = q.value.trim();
    let r = byLabel.get(v);
    if (!r && v) {
      const low = v.toLowerCase();
      r = index.find(x => x.label.toLowerCase() === low) || index.find(x => x.label.toLowerCase().startsWith(low));
    }
    if (!r) return;
    const sel = form.elements.bp;
    sel.value = String(r.bp);
    if (r.target) form.dataset.keepTarget = String(r.target);
    q.value = ''; q.blur();
    fromForm(sel);
  }
  q.addEventListener('change', pick);
  q.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); pick(); } });

  // forms inside a swapped-in panel (the research calculator) recalculate that panel in place
  const panelForm = f => { const p = new URLSearchParams(new FormData(f)); for (const [k, v] of [...p]) if (v === '') p.delete(k);
    const a = document.activeElement, name = a && a.name, pos = a && a.selectionStart;
    load(f.dataset.get + '?' + p.toString(), f.dataset.target).then(() => {
      const n = name && document.querySelector('.ore-rform [name="' + name + '"]');
      if (n && a.tagName === 'INPUT') { n.focus(); try { n.setSelectionRange(pos, pos); } catch (_) {} }
    }); };
  document.addEventListener('change', e => { const f = e.target.closest('.ore-rform'); if (f) panelForm(f); });
  document.addEventListener('input', e => { const f = e.target.closest('.ore-rform'); if (!f || e.target.tagName !== 'INPUT') return;
    clearTimeout(timer); timer = setTimeout(() => panelForm(f), 300); });
  document.addEventListener('submit', e => { if (e.target.closest('.ore-rform')) { e.preventDefault(); panelForm(e.target); } });

  document.addEventListener('click', e => {
    const set = e.target.closest('[data-set]');                 // a decryptor row picks that decryptor
    if (set) {
      const f = document.querySelector(set.dataset.set);
      if (f) { f.value = set.dataset.value; f.dispatchEvent(new Event('change', { bubbles: true })); }
      return;
    }
    const g = e.target.closest('[data-get]:not(form):not([data-trigger])');
    if (!g) return;
    const url = g.dataset.get;
    const target = g.dataset.target || '#inv-main';
    if (target !== '#inv-main') { e.stopPropagation(); load(url, target); return; }
    const bp = new URL(url, location.origin).searchParams.get('bp');
    if (bp && form.elements.bp) form.elements.bp.value = bp;     // keep the picker in step with a clicked row
    go(url, g.dataset.nav === 'replace' ? 'replace' : 'push');
  });

  document.addEventListener('keydown', e => {
    const typing = /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName);
    if (e.key === '/' && !typing) { e.preventDefault(); q.focus(); }
    else if (e.key === 'Escape' && !typing && (history.state || {}).trail && history.state.trail.length) history.back();
  });

  // ---------- hover text that floats above everything (never clipped by a table or panel)
  let tip;
  root.classList.add('inv-tips');
  document.addEventListener('mouseover', e => {
    const t = e.target.closest('.ore-hud [data-tip]');
    if (!t) return;
    if (!tip) { tip = document.createElement('div'); tip.className = 'inv-tip'; root.appendChild(tip); }
    tip.textContent = t.dataset.tip;
    tip.hidden = false;
    const r = t.getBoundingClientRect(), w = tip.offsetWidth, h = tip.offsetHeight;
    let x = Math.min(window.innerWidth - w - 8, Math.max(8, r.left + r.width / 2 - w / 2));
    let y = r.bottom + 8;
    if (y + h > window.innerHeight - 8) y = r.top - h - 8;
    tip.style.left = x + 'px'; tip.style.top = y + 'px';
  });
  document.addEventListener('mouseout', e => { if (tip && e.target.closest('[data-tip]') && !e.relatedTarget?.closest?.('[data-tip]')) tip.hidden = true; });
  document.addEventListener('scroll', () => { if (tip) tip.hidden = true; }, true);

  // ---------- first view
  const start = main.dataset.get;
  if (!history.state || !history.state.view) history.replaceState({ view: start, trail: [] }, '', location.href);
  load((history.state && history.state.view) || start, '#inv-main');
})();

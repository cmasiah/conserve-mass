/* The Export pop-up on the Cherry Orchard page (and the officers' Stock page). Pick Needed,
   All or By container: the list is shown in the pop-up, a click copies it, and the two
   download links save it as .txt or .csv. The page behind it is never touched or left. */
(() => {
  const d = document.getElementById('exp-dlg');
  const open = document.getElementById('exp-open');
  if (!d || !open) return;
  const base = d.dataset.base || '';
  const out = d.querySelector('[data-exp-out]'), box = d.querySelector('[data-exp-box]');
  const sum = d.querySelector('[data-exp-sum]'), note = d.querySelector('[data-exp-note]');
  const picks = [...d.querySelectorAll('[data-exp]')], links = [...d.querySelectorAll('[data-exp-dl]')];
  const PILL = { Out: 'hv-pill-cap', Low: 'hv-pill-cap', Warn: 'hv-pill-front', Attention: 'hv-pill-front', OK: 'hv-pill-ok' };
  let text = '', lines = 0, asked = 0;
  const el = (tag, cls, txt) => { const e = document.createElement(tag); if (cls) e.className = cls; if (txt !== undefined) e.textContent = txt; return e; };
  const reset = () => {
    picks.forEach((b) => b.setAttribute('aria-pressed', 'false'));
    out.hidden = true; box.replaceChildren(); note.textContent = ''; text = ''; lines = 0;
  };
  const table = (t) => {
    const tb = el('table', 'ore-t sortable'); tb.dataset.sortKey = 'cherry-export-' + t.what;
    const hr = el('tr');
    t.cols.forEach((c) => { const th = el('th', c.num ? 'num' : '', c.label); th.dataset.sort = c.num ? 'num' : 'text'; hr.append(th); });
    const head = el('thead'); head.append(hr);
    const body = el('tbody');
    t.rows.forEach((r) => {
      const tr = el('tr');
      t.cols.forEach((c) => {
        const v = r[c.key], td = el('td', c.num ? 'num' : '');
        td.dataset.v = String(v);
        if (c.key === 'level') td.append(el('i', 'hv-pill ' + (PILL[v] || ''), v));
        else td.textContent = c.num ? Number(v).toLocaleString('en-US') : String(v);
        if (c.key === 'refill' && !v) { td.textContent = '\u2014'; td.classList.add('dim'); }
        tr.append(td);
      });
      body.append(tr);
    });
    tb.append(head, body);
    return tb;
  };
  const show = async (btn) => {
    const what = btn.dataset.exp, mine = ++asked;
    picks.forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
    out.hidden = false; box.replaceChildren(); note.textContent = ''; text = ''; sum.textContent = 'Loading\u2026';
    links.forEach((a) => { a.hidden = true; });
    let t;
    try {
      const r = await fetch(base + '/export/' + what + '.json', { credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      t = await r.json();
    } catch (_) { if (mine === asked) sum.textContent = 'Could not load it'; return; }
    if (mine !== asked) return;                       // another choice was clicked meanwhile
    text = t.text; lines = t.count;
    sum.textContent = t.label + ' \u00b7 ' + t.count.toLocaleString('en-US') + ' line' + (t.count === 1 ? '' : 's') + ' \u00b7 ' + t.stamp;
    if (!t.count) { box.append(el('span', 'ore-empty', what === 'needed' ? 'Nothing needs refilling' : 'Nothing in stock')); return; }
    box.append(table(t));
    if (window.cmassSortable) window.cmassSortable(box);
    links.forEach((a) => { a.href = base + '/export/' + what + '.' + a.dataset.expDl; a.setAttribute('download', t.file + '.' + a.dataset.expDl); a.hidden = false; });
  };
  const copy = async () => {
    if (!text) return;
    const ok = await window.cmassCopy(text);
    note.textContent = ok ? 'Copied ' + lines.toLocaleString('en-US') + ' line' + (lines === 1 ? '' : 's') : 'Copy failed: select the list and press Ctrl+C';
  };
  open.addEventListener('click', () => { reset(); d.showModal(); });
  d.addEventListener('click', (e) => {
    if (e.target === d || e.target.closest('[data-dlg-close]')) { d.close(); return; }
    const pick = e.target.closest('[data-exp]');
    if (pick) { show(pick); return; }
    if (e.target.closest('[data-exp-copy]') || e.target.closest('[data-exp-box] tbody')) copy();
  });
})();

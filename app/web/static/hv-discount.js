/* A job's one-time discount, worked out live: type a percentage (or tap a preset) and the quote
   around it shows the new price, ISK/m³, profit and gaps. Apply saves it. Shared by the Command
   Center's card and the job page. */
(() => {
  const isk = v => {
    for (const [d, s] of [[1e12, 'T'], [1e9, 'B'], [1e6, 'M'], [1e3, 'K']])
      if (Math.abs(v) >= d) return (v / d).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + s;
    return Math.round(v).toLocaleString('en-US');
  };
  const whole = v => Math.round(v).toLocaleString('en-US');
  const gap = v => (v < 0 ? '-' : '+') + Math.abs(v * 100).toFixed(0) + '%';
  const read = f => {
    const t = f.elements.pct.value.replace('%', '').replace(',', '.').trim();
    const n = t === '' ? 0 : Number(t);
    return Number.isFinite(n) && n >= 0 && n <= 100 ? n : null;
  };

  function show(f) {
    const box = f.closest('.hv-quote'), d = f.dataset, pct = read(f);
    f.classList.toggle('is-bad', pct === null);
    const apply = f.querySelector('[data-apply]'), saved = Number(d.saved);
    apply.hidden = pct === null || pct === saved;
    f.querySelectorAll('.hv-seg-b').forEach(b => b.classList.toggle('on', Number(b.dataset.off) === pct && pct > 0));
    if (pct === null || !box) return;
    const base = Number(d.base), off = (base - Number(d.tax)) * pct / 100, price = base - off, m3 = Number(d.m3);
    const set = (k, text, clip) => box.querySelectorAll(`[data-q="${k}"]`).forEach(el => {
      el.textContent = text;
      if (clip !== undefined && el.dataset.clip !== undefined) el.dataset.clip = String(Math.round(clip));
    });
    const profit = price - Number(d.burn);
    set('label', pct === saved ? 'Quote' : 'Preview');
    set('price', whole(price), price);
    set('you', isk(price), price);
    set('per', m3 && price ? whole(price / m3) + '/m³' : '');
    set('off', off ? '−' + isk(off) : '');
    set('profit', isk(profit));
    box.querySelectorAll('[data-q="profit"]').forEach(el => { el.classList.toggle('pos', profit >= 0); el.classList.toggle('neg', profit < 0); });
    if (Number(d.competitor)) set('vs-competitor', gap(price / Number(d.competitor) - 1));
    if (Number(d.rateCard)) set('vs-rate-card', gap(price / Number(d.rateCard) - 1));
    box.querySelectorAll('[data-q="base"]').forEach(el => { el.hidden = !off; });
  }

  document.addEventListener('input', e => {
    const f = e.target.closest('form[data-discount]');
    if (f) show(f);
  });
  document.addEventListener('click', e => {
    const b = e.target.closest('form[data-discount] [data-off]');
    if (!b) return;
    const f = b.closest('form');
    f.elements.pct.value = b.dataset.off === '0' ? '' : b.dataset.off;
    show(f);
    if (b.dataset.off === '0') f.requestSubmit();          // Remove saves at once
  });
  document.addEventListener('submit', async e => {
    const f = e.target.closest('form[data-discount]');
    if (!f) return;
    if (read(f) === null) { e.preventDefault(); return; }
    const drawer = f.closest('#hv-drawer');
    if (!drawer) return;                                   // the job page: a plain post and back
    e.preventDefault();
    try {
      const r = await fetch(f.action, { method: 'POST', body: new FormData(f), credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } });
      if (!r.ok) throw new Error(String(r.status));
      drawer.innerHTML = await r.text();
      if (window.cmassSortable) window.cmassSortable(drawer);
    } catch (_) { f.querySelector('[data-apply]').textContent = 'Not saved, retry'; }
  });
})();

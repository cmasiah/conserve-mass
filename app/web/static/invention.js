/* Invention Advisor: live recalculation. Plain fetch, written so each hook maps onto HTMX later:
   data-get -> hx-get, data-target -> hx-target, data-trigger -> hx-trigger, data-oob -> hx-swap-oob. */
(() => {
  const form = document.getElementById('inv-form');
  let seq = 0;

  async function load(url, targetSel) {
    const n = ++seq;
    const el = document.querySelector(targetSel || '#inv-main');
    if (!el) return;
    el.classList.add('is-loading');
    let html;
    try { html = await (await fetch(url, { headers: { 'X-Requested-With': 'fetch' } })).text(); }
    catch (_) { el.classList.remove('is-loading'); return; }
    if (n !== seq) return;                         // a newer request is already running
    const doc = new DOMParser().parseFromString(html, 'text/html');
    doc.querySelectorAll('[data-oob]').forEach(o => {
      const t = document.querySelector(o.dataset.oob);
      if (t) {
        if (t.tagName === 'SELECT' && o.firstElementChild) t.replaceWith(o.firstElementChild);
        else t.innerHTML = o.innerHTML;
      }
      o.remove();
    });
    el.innerHTML = doc.body.innerHTML;
    el.classList.remove('is-loading');
  }

  function fromForm(changed) {
    const p = new URLSearchParams(new FormData(form));
    for (const [k, v] of [...p]) if (v === '') p.delete(k);
    if (changed && changed.name === 'bp') p.delete('target');   // its targets belonged to the old blueprint
    const q = p.toString();
    if (form.dataset.push) history.replaceState(null, '', location.pathname + (q ? '?' + q : ''));
    load(form.dataset.get + (q ? '?' + q : ''), form.dataset.target);
  }

  let timer;
  form.addEventListener('change', e => { clearTimeout(timer); fromForm(e.target); });
  form.addEventListener('input', e => {
    if (e.target.tagName !== 'INPUT') return;
    clearTimeout(timer); timer = setTimeout(() => fromForm(e.target), 300);
  });
  form.addEventListener('submit', e => { e.preventDefault(); fromForm(null); });

  // forms inside a swapped-in panel (the research calculator) recalculate that panel in place
  const panelForm = f => { const p = new URLSearchParams(new FormData(f)); for (const [k, v] of [...p]) if (v === '') p.delete(k);
    const a = document.activeElement, name = a && a.name, pos = a && a.selectionStart;
    load(f.dataset.get + '?' + p.toString(), f.dataset.target).then(() => {     // the panel was rebuilt: keep typing where you were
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
    const bp = new URL(url, location.origin).searchParams.get('bp');
    if (bp && form.elements.bp && !url.includes('/source')) form.elements.bp.value = bp;     // keep the picker in step with a clicked row
    load(url, g.dataset.target);
  });

  document.querySelectorAll('[data-trigger="load"]').forEach(el => load(el.dataset.get, '#' + el.id));
})();

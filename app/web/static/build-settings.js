// Industry > Build > Settings: the few behaviours its forms need.
(() => {
  // A control tied to a structure's form by its form="" attribute saves when it changes.
  document.addEventListener('change', (e) => {
    const t = e.target;
    if (t.matches && t.matches('[data-st-auto]') && t.form) t.form.requestSubmit();
  });
  // Markets: typing a name in the empty last row adds the next one, up to the limit.
  const body = document.querySelector('.market-rows');
  if (!body) return;
  body.addEventListener('input', (e) => {
    const row = e.target.closest('tr');
    if (!row || !row.classList.contains('add-row') || !e.target.value.trim()) return;
    row.classList.remove('add-row');
    row.querySelector('input').placeholder = '';
    const n = body.rows.length;
    if (n >= +body.dataset.max) return;
    const next = row.cloneNode(true);
    next.classList.add('add-row');
    next.querySelectorAll('input').forEach((i) => { i.value = ''; i.name = i.name.replace(/_\d+$/, '_' + n); });
    next.querySelector('input').placeholder = 'Add a market';
    body.appendChild(next);
  });
})();

// System autocomplete, one for the whole app: every box where a system is typed
// (input[data-ac]) offers matching systems as you type, from all of New Eden, best match first
// ("ac2" finds AC2E-3, "jta" finds Jita). ↑↓ choose, Enter or Tab pick, Esc closes.
//   data-ac          one system
//   data-ac="multi"  several, comma separated: the one being typed is completed
// Nothing to set up: boxes added later (new rows, pop-ups) work too. The list is pinned to the
// window, so tables and drawers don't clip it. It takes over from a browser list= on the box.
(function () {
  const esc = window.cmassEsc || ((s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => '&#' + c.charCodeAt(0) + ';'));
  const box = document.createElement('div');
  box.className = 'sysac'; box.hidden = true; box.setAttribute('role', 'listbox');
  let input = null, items = [], active = -1, timer = null, seq = 0;
  const multi = () => input.dataset.ac === 'multi';
  const typed = () => (multi() ? input.value.slice(input.value.lastIndexOf(',') + 1) : input.value).trim();
  const close = () => { box.hidden = true; active = -1; if (input) input.classList.remove('sysac-on'); };
  const mark = (name, q) => {
    const i = name.toLowerCase().indexOf(q.toLowerCase());
    return i < 0 || !q ? esc(name) : esc(name.slice(0, i)) + '<b>' + esc(name.slice(i, i + q.length)) + '</b>' + esc(name.slice(i + q.length));
  };
  function place() {                                       // under the box, or above it when there's no room
    const r = input.getBoundingClientRect(), w = Math.max(r.width, 340);
    const below = innerHeight - r.bottom - 12, above = r.top - 12, up = below < 220 && above > below;
    box.style.width = w + 'px';
    box.style.left = Math.max(8, Math.min(r.left, innerWidth - w - 8)) + 'px';
    box.style.maxHeight = Math.max(120, Math.min(400, up ? above : below)) + 'px';
    box.style.top = up ? '' : (r.bottom + 4) + 'px';
    box.style.bottom = up ? (innerHeight - r.top + 4) + 'px' : '';
  }
  function draw() {
    const q = typed();
    if (!items.length) {
      box.innerHTML = '<div class="sysac-empty">No system matches “' + esc(q) + '”</div>';
    } else {
      box.innerHTML = items.map((s, i) => {
        const cls = s.sec >= 0.45 ? 'hs' : (s.sec > 0 ? 'ls' : 'ns');
        return `<div class="sysac-item${i === active ? ' on' : ''}" data-i="${i}" role="option">` +
          `<span class="sec ${cls}">${s.sec.toFixed(1)}</span><span class="sysac-name">${mark(s.name, q)}</span>` +
          `<span class="sysac-region">${esc(s.region)}</span>${s.cyno ? '' : '<span class="sysac-nocyno">NO CYNO</span>'}</div>`;
      }).join('') + '<div class="sysac-foot">↑↓ choose · Enter pick · Esc close</div>';
    }
    (input.closest('dialog') || document.body).appendChild(box);      // inside an open pop-up, or it sits behind it
    box.hidden = false; input.classList.add('sysac-on');
    place();
    const on = box.querySelector('.sysac-item.on'); if (on) on.scrollIntoView({ block: 'nearest' });
  }
  function pick(i) {
    if (!items[i]) return;
    const v = input.value, cut = v.lastIndexOf(',') + 1;
    input.value = multi() ? v.slice(0, cut) + (cut ? ' ' : '') + items[i].name : items[i].name;
    close();
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }
  async function load() {
    const q = typed(), mine = ++seq, el = input;
    if (!q) { items = []; close(); return; }
    try {
      const r = await fetch('/jump/systems?q=' + encodeURIComponent(q));
      if (mine !== seq || el !== input || document.activeElement !== el) return;
      items = r.ok ? await r.json() : []; active = items.length ? 0 : -1; draw();
    } catch (_) { /* offline: leave the list closed */ }
  }
  const mine = (e) => e.target instanceof HTMLInputElement && e.target.matches('input[data-ac]');
  document.addEventListener('focusin', (e) => {
    if (!mine(e)) return;
    if (input && input !== e.target) close();
    input = e.target;
    input.removeAttribute('list');
    if (!multi()) input.select();
    if (typed()) load();
  });
  document.addEventListener('input', (e) => { if (mine(e)) { input = e.target; clearTimeout(timer); timer = setTimeout(load, 120); } });
  document.addEventListener('keydown', (e) => {
    if (box.hidden || e.target !== input) return;
    if (e.key === 'ArrowDown') { active = Math.min(items.length - 1, active + 1); draw(); e.preventDefault(); }
    else if (e.key === 'ArrowUp') { active = Math.max(0, active - 1); draw(); e.preventDefault(); }
    else if ((e.key === 'Enter' || e.key === 'Tab') && active >= 0) { pick(active); if (e.key === 'Enter') e.preventDefault(); }
    else if (e.key === 'Escape') { close(); e.preventDefault(); e.stopPropagation(); }
  }, true);
  document.addEventListener('focusout', (e) => { if (e.target === input) { ++seq; setTimeout(() => { if (document.activeElement !== input) close(); }, 150); } });
  box.addEventListener('mousedown', (e) => { const el = e.target.closest('.sysac-item'); if (el) pick(+el.dataset.i); e.preventDefault(); });
  box.addEventListener('mousemove', (e) => {
    const el = e.target.closest('.sysac-item');
    if (el && +el.dataset.i !== active) { active = +el.dataset.i; box.querySelectorAll('.sysac-item').forEach((x) => x.classList.toggle('on', x === el)); }
  });
  window.addEventListener('scroll', (e) => { if (!box.hidden && e.target !== box) place(); }, true);
  window.addEventListener('resize', () => { if (!box.hidden) place(); });
})();

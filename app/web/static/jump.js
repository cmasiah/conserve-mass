/* Jump Planner: who can fly the picked ship, system autocomplete (fuzzy, from /jump/systems)
   and busy buttons. The map and manifest are the Command Center's (hauling-v2.js). */
(() => {
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const pf = document.getElementById('plan-form');

  // ---------------------------------------------------------------- who can fly it
  const shipSel = document.getElementById('jp-ship'), crewBox = document.getElementById('jp-crew');
  let crew = {};
  try { crew = JSON.parse((document.getElementById('jp-crew-data') || {}).textContent || '{}'); } catch (_) { /* none */ }
  const pips = (lv) => '<span class="jp-pips">' + [1, 2, 3, 4, 5].map((i) => `<i class="${i <= lv ? 'on' : ''}"></i>`).join('') + '</span>';
  function drawCrew() {
    if (!shipSel || !crewBox) return;
    const opt = shipSel.selectedOptions[0];
    const jfOn = !!(opt && opt.parentNode.hasAttribute('data-jf'));
    const jfF = document.getElementById('jf-f'); if (jfF) jfF.hidden = !jfOn;
    const rows = crew[shipSel.value] || [];
    const can = rows.filter((r) => r.can !== null), unknown = rows.filter((r) => r.can === null);
    if (!rows.length) { crewBox.innerHTML = '<span class="jp-none">Nobody linked can fly this hull.</span>'; return; }
    crewBox.innerHTML = `<span class="jp-crew-h">Can fly · ${can.length}</span>` + can.map((r) => {
      const main = r.skills[0];                                    // CCP lists the hull's own class skill first (Carrier, Dreadnought…)
      const lvl = main ? main.level : 0;
      const tag = lvl >= 5 ? 'trained' : lvl >= 4 ? 'solid' : lvl <= 1 ? 'sit-in' : 'learning';
      const tip = r.skills.map((k) => `${k.name} ${k.level} (needs ${k.need})`).join('\n') +
        `\nJump Drive Calibration ${r.jdc} · Jump Fuel Conservation ${r.jfc}` + (jfOn ? ` · Jump Freighters ${r.jf}` : '') +
        '\nClick to plan with these skills';
      const fat = r.fatigue === null || r.fatigue === undefined ? '' :
        `<span class="jp-fat ${r.fatigue ? 'tired' : ''}">${r.fatigue ? Math.floor(r.fatigue / 60) + 'h' + String(r.fatigue % 60).padStart(2, '0') : 'rested'}</span>`;
      return `<button type="button" class="jp-pilot jp-${tag}" data-tip="${esc(tip)}" data-jdc="${r.jdc}" data-jfc="${r.jfc}" data-jf="${r.jf}">` +
        `<b>${esc(r.name)}</b><span class="jp-skill">${esc(main ? main.name : '')} ${pips(lvl)}</span>` +
        `<span class="jp-jump">JDC ${r.jdc} · JFC ${r.jfc}${jfOn ? ' · JF ' + r.jf : ''}</span>${fat}</button>`;
    }).join('') + (unknown.length ? `<span class="jp-none" data-tip="${esc(unknown.map((r) => r.name).join('\n'))}">+${unknown.length} with no skills synced</span>` : '');
  }
  if (shipSel) shipSel.addEventListener('change', drawCrew);
  if (crewBox) crewBox.addEventListener('click', (e) => {
    const b = e.target.closest('.jp-pilot'); if (!b || !pf) return;
    for (const k of ['jdc', 'jfc', 'jf']) if (pf.elements[k]) pf.elements[k].value = b.dataset[k];
    crewBox.querySelectorAll('.jp-pilot').forEach((x) => x.classList.toggle('is-on', x === b));
  });
  drawCrew();

  // ---------------------------------------------------------------- system autocomplete
  const mark = (name, q) => {
    const i = name.toLowerCase().indexOf(q.toLowerCase());
    return i < 0 || !q ? esc(name) : esc(name.slice(0, i)) + '<b>' + esc(name.slice(i, i + q.length)) + '</b>' + esc(name.slice(i + q.length));
  };
  document.querySelectorAll('input[data-ac]').forEach((input) => {
    const box = document.createElement('div');
    box.className = 'ac-list'; box.hidden = true; box.setAttribute('role', 'listbox');
    input.parentElement.appendChild(box);
    let items = [], active = -1, timer = null, seq = 0;
    const close = () => { box.hidden = true; active = -1; input.parentElement.classList.remove('ac-open'); };
    const pick = (i) => { if (items[i]) { input.value = items[i].name; close(); input.dispatchEvent(new Event('change')); } };
    const draw = () => {
      const q = input.value.trim();
      if (!items.length) { box.innerHTML = '<div class="ac-empty">No system matches “' + esc(q) + '”</div>'; box.hidden = !q; return; }
      box.innerHTML = items.map((s, i) => {
        const cls = s.sec >= 0.45 ? 'hs' : (s.sec > 0 ? 'ls' : 'ns');
        return `<div class="ac-item${i === active ? ' on' : ''}" data-i="${i}" role="option">` +
          `<span class="sec ${cls}">${s.sec.toFixed(1)}</span><span class="ac-name">${mark(s.name, q)}</span>` +
          `<span class="ac-region">${esc(s.region)}</span>${s.cyno ? '' : '<span class="ac-nocyno">NO CYNO</span>'}</div>`;
      }).join('') + '<div class="ac-foot">↑↓ choose · Enter pick · Esc close</div>';
      box.hidden = false; input.parentElement.classList.add('ac-open');
      const on = box.querySelector('.ac-item.on'); if (on) on.scrollIntoView({ block: 'nearest' });
    };
    const load = async () => {
      const q = input.value.trim(); const mine = ++seq;
      if (!q) { items = []; close(); return; }
      try {
        const r = await fetch('/jump/systems?q=' + encodeURIComponent(q));
        if (mine !== seq) return;
        items = r.ok ? await r.json() : []; active = items.length ? 0 : -1; draw();
      } catch (_) { /* offline: leave the box closed */ }
    };
    input.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(load, 120); });
    input.addEventListener('focus', () => { input.select(); if (input.value.trim()) load(); });
    input.addEventListener('keydown', (e) => {
      if (box.hidden) return;
      if (e.key === 'ArrowDown') { active = Math.min(items.length - 1, active + 1); draw(); e.preventDefault(); }
      else if (e.key === 'ArrowUp') { active = Math.max(0, active - 1); draw(); e.preventDefault(); }
      else if ((e.key === 'Enter' || e.key === 'Tab') && active >= 0) { pick(active); if (e.key === 'Enter') e.preventDefault(); }
      else if (e.key === 'Escape') close();
    });
    box.addEventListener('mousedown', (e) => { const el = e.target.closest('.ac-item'); if (el) { pick(+el.dataset.i); e.preventDefault(); } });
    box.addEventListener('mousemove', (e) => { const el = e.target.closest('.ac-item'); if (el && +el.dataset.i !== active) { active = +el.dataset.i; box.querySelectorAll('.ac-item').forEach((x) => x.classList.toggle('on', x === el)); } });
    input.addEventListener('blur', () => setTimeout(close, 150));
  });

  // ---------------------------------------------------------------- the form
  // From and To are both needed: mark the empty one instead of showing an error.
  if (pf && pf.elements.frm && pf.elements.to) {
    const need = () => ['frm', 'to'].forEach((n) => {
      const el = pf.elements[n];
      el.closest('label').classList.toggle('is-missing', !el.value.trim());
    });
    pf.addEventListener('submit', (e) => {
      if (!pf.elements.frm.value.trim() || !pf.elements.to.value.trim()) {
        e.preventDefault(); e.stopImmediatePropagation(); need();
        (pf.elements.frm.value.trim() ? pf.elements.to : pf.elements.frm).focus();
      }
    }, true);
    pf.addEventListener('input', (e) => {
      if (e.target.name === 'frm' || e.target.name === 'to') e.target.closest('label').classList.remove('is-missing');
    });
  }
  document.querySelectorAll('form').forEach((f) => f.addEventListener('submit', () => {
    const b = f.querySelector('button[data-busy]');
    if (b) { b.dataset.label = b.textContent; b.textContent = b.dataset.busy; b.classList.add('busy'); setTimeout(() => { b.disabled = true; }, 0); }
  }));
})();

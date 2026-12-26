/* Jump Planner: who can fly the picked ship and busy buttons. System autocomplete is the
   app's shared one (system-ac.js). The map and manifest are the Command Center's (hauling-v2.js). */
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
    const can = rows.filter((r) => r.can !== null);
    if (!can.length) { crewBox.innerHTML = '<span class="jp-none">Nobody linked can fly this hull.</span>'; return; }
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
    }).join('');
  }
  if (shipSel) shipSel.addEventListener('change', drawCrew);
  if (crewBox) crewBox.addEventListener('click', (e) => {
    const b = e.target.closest('.jp-pilot'); if (!b || !pf) return;
    for (const k of ['jdc', 'jfc', 'jf']) if (pf.elements[k]) pf.elements[k].value = b.dataset[k];
    crewBox.querySelectorAll('.jp-pilot').forEach((x) => x.classList.toggle('is-on', x === b));
  });
  drawCrew();

  // System autocomplete: the shared static/system-ac.js (every input[data-ac] in the app).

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

// Discord page → Messages: a live preview of the message as Discord shows it (variables filled
// in by the server, markdown drawn by discord-md.js), the character count, and click-to-insert variables.
// One editor for all of them: channel messages, the bot's replies and DMs, announcements. The
// form says where its preview comes from (data-preview); a title box (#dc-title) and the
// announcement's style (card or plain) feed the preview too.
(() => {
  const body = document.getElementById('dc-body');
  const out = document.getElementById('dc-preview');
  if (!body || !out) return;
  const form = document.getElementById('dc-form');
  const count = document.getElementById('dc-count');
  const probs = document.getElementById('dc-problems');
  const limit = +(count && count.dataset.limit) || 2000;
  let channels = {}, roles = {};
  try { channels = JSON.parse(out.dataset.channels || '{}'); roles = JSON.parse(out.dataset.roles || '{}'); } catch (_) { /* */ }

  const { toHtml, fieldsHtml } = window.DcMd(channels, roles);            // discord-md.js
  const draw = (text) => { out.innerHTML = toHtml(text); };
  // A card's fields, as Discord lays them out: inline ones three to a row, the rest full width.
  const fieldsOut = document.getElementById('dc-fields');
  const drawFields = (fields) => {
    if (!fieldsOut) return;
    fieldsOut.innerHTML = fieldsHtml(fields);
  };

  const titleIn = document.getElementById('dc-title'), titleOut = document.getElementById('dc-title-out');
  const card = out.closest('.dc-shot') || out;
  let timer = null, seq = 0;
  const refresh = () => {
    const mine = ++seq;
    const data = new URLSearchParams();
    for (const [k, v] of new FormData(form)) if (typeof v === 'string' && k !== 'template_name') data.append(k, v);
    fetch(form.dataset.preview || '/discord/preview', { method: 'POST', credentials: 'same-origin', body: data })
      .then(r => r.ok ? r.json() : null)
      .then(j => {
        if (!j || mine !== seq) return;
        draw(j.text);
        if (j.fields) drawFields(j.fields);
        if (titleOut) { titleOut.textContent = j.title || ''; titleOut.hidden = !j.title; }
        const style = form.querySelector('[name=style]:checked');
        if (style) card.classList.toggle('dc-plainmsg', style.value === 'plain');
        if (count && j.limit) count.dataset.limit = j.limit;
        const lim = +(count && count.dataset.limit) || limit;
        if (count) { count.textContent = `${j.length.toLocaleString()} / ${lim.toLocaleString()}`; count.classList.toggle('over', j.length > lim); }
        if (probs) probs.replaceChildren(...j.problems.map(p => { const li = document.createElement('li'); li.textContent = p; return li; }));
      })
      .catch(() => { /* offline: keep the last preview */ });
  };
  const later = () => { clearTimeout(timer); timer = setTimeout(refresh, 250); };
  body.addEventListener('input', later);
  if (titleIn) titleIn.addEventListener('input', later);
  const signoff = document.getElementById('dc-signoff');
  if (signoff) signoff.addEventListener('input', later);
  const fieldsIn = document.getElementById('dc-fields-in');
  if (fieldsIn) fieldsIn.addEventListener('input', later);
  form.addEventListener('change', (e) => { if (['style', 'ping', 'rows'].includes(e.target.name)) refresh(); });
  // Variables go into the box you were last typing in (a DM has a header and a sign-off).
  let target = body;
  form.querySelectorAll('textarea, input[type=text], input:not([type])').forEach(el => el.addEventListener('focus', () => { target = el; }));
  refresh();

  // Click a variable: it goes where the cursor is, and the preview follows.
  document.querySelectorAll('[data-insert]').forEach(b => b.addEventListener('click', () => {
    const box = target || body, v = b.dataset.insert, at = box.selectionStart ?? box.value.length, end = box.selectionEnd ?? at;
    box.setRangeText(v, at, end, 'end');
    box.focus();
    box.dispatchEvent(new Event('input', { bubbles: true }));
    form.dispatchEvent(new Event('change', { bubbles: true }));          // the unsaved drop (ui.js)
  }));
  // Variables drawer: the button opens it; Esc or a click anywhere outside closes it.
  const drawer = document.getElementById('dc-vars'), opener = document.querySelector('.dc-vars-open');
  const setOpen = (on) => {
    if (!drawer) return;
    drawer.hidden = !on;
    if (opener) opener.setAttribute('aria-expanded', String(on));
    if (on) { const f = document.getElementById('dc-find'); if (f) f.focus({ preventScroll: true }); }
  };
  if (opener) opener.addEventListener('click', (e) => { e.stopPropagation(); setOpen(drawer.hidden); });
  document.addEventListener('click', (e) => {
    if (!drawer || drawer.hidden) return;
    if (e.target.closest('.dc-vars-x') || !drawer.contains(e.target)) setOpen(false);
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && drawer && !drawer.hidden) setOpen(false); });
  const find = document.getElementById('dc-find');
  if (find) find.addEventListener('input', () => {
    const q = find.value.trim().toLowerCase();
    document.querySelectorAll('.dc-varlist li').forEach(li => { li.hidden = q && !li.dataset.find.includes(q); });
  });
  // Tab types a tab in the text instead of leaving the box
  body.addEventListener('keydown', (e) => {
    if (e.key === 'Tab' && !e.shiftKey && !e.ctrlKey && !e.metaKey) { e.preventDefault(); body.setRangeText('  ', body.selectionStart, body.selectionEnd, 'end'); body.dispatchEvent(new Event('input', { bubbles: true })); }
  });
})();

// The Preview drawer: "As Discord shows it" slides in from the right. Unlike the other drawers
// it stays open while you click through channels and messages (remembered in this browser);
// only its tab or ✕ closes it.
(() => {
  const pane = document.getElementById('dc-prev');
  if (!pane) return;
  const KEY = 'dc.preview', root = document.documentElement;
  let open = false;
  try { open = localStorage.getItem(KEY) === '1'; } catch (e) { /* private mode */ }
  const tab = document.createElement('button');
  tab.type = 'button'; tab.className = 'dc-prev-tab'; tab.setAttribute('aria-controls', 'dc-prev');
  tab.innerHTML = '<span>Preview</span>';
  document.body.appendChild(tab);
  const paint = () => {
    root.classList.toggle('dc-prev-open', open);
    tab.setAttribute('aria-expanded', String(open));
    pane.setAttribute('aria-hidden', String(!open));
  };
  const set = (v) => { open = v; paint(); try { localStorage.setItem(KEY, v ? '1' : '0'); } catch (e) { /* private mode */ } };
  root.classList.add('dc-prev-instant');           // opening on a new page: already there, no slide
  paint();
  requestAnimationFrame(() => requestAnimationFrame(() => root.classList.remove('dc-prev-instant')));
  tab.addEventListener('click', () => set(!open));
  pane.querySelector('.dc-prev-x').addEventListener('click', () => set(false));
})();

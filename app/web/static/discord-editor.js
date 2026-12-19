// Discord page → Messages: a live preview of the message as Discord shows it (variables filled
// in by the server, markdown drawn here), the character count, and click-to-insert variables.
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

  const EMOJI = { moneybag: '💰', truck: '🚚', package: '📦', rocket: '🚀', warning: '⚠️', white_check_mark: '✅', x: '❌',
    bell: '🔔', no_bell: '🔕', sos: '🆘', pushpin: '📌', memo: '📝', clock: '🕒', star: '⭐', fire: '🔥', link: '🔗',
    point_right: '👉', information_source: 'ℹ️', moneybag_: '💰', satellite: '🛰️', ship: '🚢', gem: '💎', handshake: '🤝',
    construction_site: '🏗️', shield: '🛡️', desktop: '🖥️', lock: '🔒', one: '1️⃣', two: '2️⃣', three: '3️⃣',
    four: '4️⃣', clipboard: '📋', fire_extinguisher: '🧯', small_red_triangle_down: '🔻' };
  const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const stamp = (t, f) => {
    const d = new Date(t * 1000);
    if (f === 'R') { const days = Math.round((d - Date.now()) / 864e5); return days === 0 ? 'today' : days > 0 ? `in ${days} days` : `${-days} days ago`; }
    if (f === 'D' || f === 'd') return d.toLocaleDateString(undefined, { day: 'numeric', month: 'long', year: 'numeric' });
    if (f === 't' || f === 'T') return d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
    return d.toLocaleString(undefined, { day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit' });
  };
  // Inline marks, on text that is already HTML-escaped (so &lt;#123&gt; is a channel mention).
  const inline = (s) => {
    const code = [];
    s = s.replace(/`([^`]+)`/g, (_m, c) => { code.push(c); return `\u0000${code.length - 1}\u0000`; });
    s = s
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
      .replace(/\*\*\*(.+?)\*\*\*/g, '<b><i>$1</i></b>')
      .replace(/\*\*(.+?)\*\*/g, '<b>$1</b>')
      .replace(/__(.+?)__/g, '<u>$1</u>')
      .replace(/(^|[^*])\*([^*\s][^*]*?)\*/g, '$1<i>$2</i>')
      .replace(/(^|\W)_([^_\s][^_]*?)_(?=\W|$)/g, '$1<i>$2</i>')
      .replace(/~~(.+?)~~/g, '<s>$1</s>')
      .replace(/\|\|(.+?)\|\|/g, '<span class="dc-spoiler">$1</span>')
      .replace(/&lt;#(\d+)&gt;/g, (_m, id) => `<span class="dc-mention">#${esc(channels[id] || 'unknown-channel')}</span>`)
      .replace(/&lt;@&amp;(\d+)&gt;/g, (_m, id) => `<span class="dc-mention">@${esc(roles[id] || 'unknown-role')}</span>`)
      .replace(/&lt;@!?(\d+)&gt;/g, '<span class="dc-mention">@user</span>')
      .replace(/&lt;t:(\d+)(?::([tTdDfFR]))?&gt;/g, (_m, t, f) => `<span class="dc-time">${esc(stamp(+t, f || 'f'))}</span>`)
      .replace(/:([a-z0-9_]+):/g, (m, n) => EMOJI[n] || m);
    return s.replace(/\u0000(\d+)\u0000/g, (_m, i) => `<code>${code[+i]}</code>`);
  };
  const toHtml = (text) => {
    const lines = esc(text).split('\n');
    const html = [];
    let list = null, fence = null;
    const close = () => { if (list) { html.push(`</${list}>`); list = null; } };
    for (const line of lines) {
      if (fence !== null) {
        if (/^```/.test(line)) { html.push(`<pre>${fence.join('\n')}</pre>`); fence = null; } else fence.push(line);
        continue;
      }
      if (/^```/.test(line)) { close(); fence = []; continue; }
      let m;
      if ((m = line.match(/^(#{1,3}) (.*)$/))) { close(); html.push(`<div class="dc-h${m[1].length}">${inline(m[2])}</div>`); continue; }
      if ((m = line.match(/^-# (.*)$/))) { close(); html.push(`<div class="dc-sub">${inline(m[1])}</div>`); continue; }
      if ((m = line.match(/^&gt; ?(.*)$/))) { close(); html.push(`<div class="dc-quote">${inline(m[1]) || '&nbsp;'}</div>`); continue; }
      if ((m = line.match(/^\s*[-*] (.*)$/))) { if (list !== 'ul') { close(); html.push('<ul>'); list = 'ul'; } html.push(`<li>${inline(m[1])}</li>`); continue; }
      if ((m = line.match(/^\s*\d+\. (.*)$/))) { if (list !== 'ol') { close(); html.push('<ol>'); list = 'ol'; } html.push(`<li>${inline(m[1])}</li>`); continue; }
      close();
      html.push(line.trim() ? `<div>${inline(line)}</div>` : '<div class="dc-gap"></div>');
    }
    close();
    if (fence !== null) html.push(`<pre>${fence.join('\n')}</pre>`);
    return html.join('');
  };
  const draw = (text) => { out.innerHTML = toHtml(text); };
  // A card's fields, as Discord lays them out: inline ones three to a row, the rest full width.
  const fieldsOut = document.getElementById('dc-fields');
  const drawFields = (fields) => {
    if (!fieldsOut) return;
    fieldsOut.innerHTML = (fields || []).map(([name, value, inline]) => {
      const blank = (x) => !x || x === '\u200b';
      return `<div class="dc-field${inline ? '' : ' dc-field-wide'}">${blank(name) ? '' : `<div class="dc-field-n">${esc(name)}</div>`}`
        + `<div class="dc-field-v">${blank(value) ? '' : toHtml(value)}</div></div>`;
    }).join('');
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

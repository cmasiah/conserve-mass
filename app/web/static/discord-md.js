// Discord's markdown drawn as Discord shows it, for the message editor's preview and for the
// pop-up of a message that was sent. DcMd(channels, roles, users) gives { toHtml, fieldsHtml }; all
// text is escaped first. In a pop-up, [data-dc-md] (its text) and [data-dc-fields] (JSON) are
// drawn, with the names in [data-dc-users] ({id: name}) for the people mentioned.
window.DcMd = (channels = {}, roles = {}, users = {}) => {
  const EMOJI = { moneybag: '💰', truck: '🚚', package: '📦', rocket: '🚀', warning: '⚠️', white_check_mark: '✅', x: '❌',
    bell: '🔔', no_bell: '🔕', sos: '🆘', pushpin: '📌', memo: '📝', clock: '🕒', star: '⭐', fire: '🔥', link: '🔗',
    point_right: '👉', information_source: 'ℹ️', moneybag_: '💰', satellite: '🛰️', ship: '🚢', gem: '💎', handshake: '🤝',
    construction_site: '🏗️', shield: '🛡️', desktop: '🖥️', lock: '🔒', one: '1️⃣', two: '2️⃣', three: '3️⃣',
    four: '4️⃣', clipboard: '📋', fire_extinguisher: '🧯', small_red_triangle_down: '🔻' };
  const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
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
      .replace(/&lt;@!?(\d+)&gt;/g, (_m, id) => `<span class="dc-mention">@${esc(users[id] || 'user')}</span>`)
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
  // A card's fields, as Discord lays them out: inline ones three to a row, the rest full width.
  const blank = (x) => !x || x === '\u200b';
  const fieldsHtml = (fields) => (fields || []).map(([name, value, inRow]) =>
    `<div class="dc-field${inRow ? '' : ' dc-field-wide'}">${blank(name) ? '' : `<div class="dc-field-n">${esc(name)}</div>`}`
    + `<div class="dc-field-v">${blank(value) ? '' : toHtml(value)}</div></div>`).join('');
  return { toHtml, fieldsHtml };
};
document.addEventListener('pop:open', (e) => {
  const known = e.target.querySelector('[data-dc-users]');
  const { toHtml, fieldsHtml } = window.DcMd({}, {}, known ? JSON.parse(known.dataset.dcUsers) : {});
  e.target.querySelectorAll('[data-dc-md]').forEach((el) => { el.innerHTML = toHtml(el.textContent); });
  e.target.querySelectorAll('[data-dc-fields]').forEach((el) => { el.innerHTML = fieldsHtml(JSON.parse(el.dataset.dcFields)); });
});

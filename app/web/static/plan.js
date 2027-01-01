// Industry › Build › Plan: the tree you work from. Every item is one tile; a click opens
// what it takes, in place; a right-click (or its dots) changes it with the app's own
// choices. The model comes from the page (#pn-model); every change posts a form and the
// page is read again.
(() => {
  const $ = (s, r = document) => r.querySelector(s);
  const root = $('.ore-hud.plan');
  if (!root) return;
  const mem = {
    get(k, d) { try { const v = sessionStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch (_) { return d; } },
    set(k, v) { try { sessionStorage.setItem(k, JSON.stringify(v)); } catch (_) { /* private mode */ } },
  };

  // ---- the folded build list remembers being open
  const list = $('#pn-list');
  if (list) {
    if (mem.get('pn-list', false)) list.open = true;
    list.addEventListener('toggle', () => mem.set('pn-list', list.open));
  }
  const src = $('#pn-model'), tree = $('#pn-tree');
  if (!src || !tree) return;
  const M = JSON.parse(src.textContent), T = M.tiles, finals = M.finals;
  const csrf = tree.dataset.csrf;
  const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const n = v => Math.round(v).toLocaleString('en-US');
  // A tile's amount: exact up to 99,999, then short (275.6K, 119.2M); the hover card has the
  // exact number. The same rule as planner.amount on the server.
  const amt = v => {
    for (const [d, u] of [[1e9, 'B'], [1e6, 'M'], [1e3, 'K']]) if (Math.abs(v) >= Math.max(d, 1e5)) return (v / d).toFixed(1) + u;
    return Math.round(v).toLocaleString('en-US');
  };
  // ISK the way every other page writes it (fmt_isk): 1.20M, 15.50K, 1,234
  const isk = v => {
    const a = Math.abs(v), two = { minimumFractionDigits: 2, maximumFractionDigits: 2 };
    for (const [d, u] of [[1e12, 'T'], [1e9, 'B'], [1e6, 'M'], [1e3, 'K']]) if (a >= d) return (v / d).toLocaleString('en-US', two) + u;
    return Math.round(v).toLocaleString('en-US');
  };
  // How well typed letters match a name: the whole text at the start, at a word start,
  // anywhere, or just the letters in order (0 = no match). Nothing typed matches everything.
  const fuzzy = (typed, name) => {
    const a = typed.toLowerCase(), b = name.toLowerCase();
    if (!a) return 1;
    const at = b.indexOf(a);
    if (at === 0) return 5;
    if (at > 0) return /[\s\-_.']/.test(b[at - 1]) ? 4 : 3;
    let i = 0;
    for (const ch of b) if (ch === a[i]) i++;
    return i === a.length ? 2 : 0;
  };
  const SOURCES = [['buy', 'JBV'], ['depth', 'Depth'], ['depth+ship', 'Depth + Shipping']];
  const SPARE_NOW = { jbv: 'Sold at JBV', jsv: 'Sold at JSV', fountain: 'Sold in Fountain', keep: 'Not sold' };      // the row that opens them says which it is
  const SPARES = [['jbv', 'JBV'], ['jsv', 'JSV'], ['fountain', 'Fountain'], ['keep', 'Not sold']];
  const CHANNELS = [['contract', 'Contract (flat price)'], ['jbv', 'Corp at JBV'], ['fountain', 'Fountain market'], ['jita', 'Jita'], ['best', 'Best of Fountain / Jita']];

  const st = { view: mem.get('pn-view', 'all'), which: mem.get('pn-which', finals[0]), open: new Set(mem.get('pn-open', [])) };
  if (!finals.includes(st.which)) st.which = finals[0];
  if (finals.length < 2) st.view = 'all';
  const save = () => { mem.set('pn-view', st.view); mem.set('pn-which', st.which); mem.set('pn-open', [...st.open]); };

  // ---- what a tile says
  // The amount still short is for the whole build, so it is only printed beside a whole-build
  // amount; beside one product's part of an item the tile says what is left to do in words.
  // What a tile says comes from the model (planner.says).
  const state = (t, whole) => [t.state, whole ? t.says : t.says_part];
  const isSet = t => !!(t.set_buy || t.picked || t.moved || (t.own && !t.fixed));
  const covered = t => t.covered || 0;

  function tile(key, path, qty) {
    const t = T[key], [cls, text] = state(t, qty === t.qty);
    const [stock, jobs] = t.bar, rows = t.card;
    const el = document.createElement('div');
    el.className = `pn-tile k-${t.kind} s-${cls}${t.act === 'reaction' && t.kind === 'made' ? ' a-react' : ''}${isSet(t) ? ' is-set' : ''}${t.at ? ' has-at' : ''}${t.wave ? ' wv-' + ((t.wave - 1) % 6 + 1) : ''}${t.below ? ' has-below b-' + (t.below.react ? 'react' : t.below.build ? 'build' : 'run') : ''}${st.open.has(path) ? ' is-open' : ''}`;
    el.dataset.key = key; el.dataset.path = path; el.tabIndex = 0;
    el.setAttribute('role', 'button'); el.setAttribute('aria-expanded', st.open.has(path) ? 'true' : 'false');
    el.dataset.tipHead = t.name; el.dataset.tipRows = JSON.stringify(rows);
    const run = t.run && t.run.length ? JSON.stringify(t.run) : '';           // the jobs it waits for: [[start, end], ...]
    if (run) el.dataset.tipTime = run;
    el.innerHTML = `<img class="ore-ic" src="/img/types/${t.id}/icon?size=64" width="32" height="32" alt="" loading="lazy" data-img-broken="hide">
      ${t.below ? `<i class="pn-b">▾${t.below.react + t.below.build + t.below.run}</i>` : ''}
      <span class="pn-n">${esc(t.name)}</span>
      ${t.at ? `<i class="pn-at${t.moved ? ' is-set' : ''}">${esc(t.at)}</i>` : ''}
      <span class="pn-l num"><b>${amt(qty)}</b><span class="pn-s"${run && text === 'Building' ? ` data-job-left="${Math.max(...t.run.map(j => j[1]))}" data-job-note=" left"` : ''}>${esc(text)}</span>${t.wave ? `<i class="pn-w">W${t.wave}</i>` : ''}</span>
      ${t.kind === 'final' ? '' : `<span class="pn-m${run && jobs ? ' is-run' : ''}"><i class="m-stock" style="width:${stock}%"></i><i class="m-jobs${t.part ? ' is-part' : ''}${run ? ' is-run' : ''}" style="width:${jobs}%">${run ? `<b data-job-bar="${run}"></b><s></s>` : ''}</i></span>`}
      <button type="button" class="pn-dots" aria-label="Change ${esc(t.name)}">⋯</button>`;
    if (run && window.cmassTimes) window.cmassTimes.apply(el);          // at once, also on a tile drawn later by opening its parent
    return el;
  }

  // A name that does not fit its tile is drawn a little smaller, down to a floor, before it is cut.
  function fitName(el) {
    const nm = el.querySelector('.pn-n');
    if (!nm || !nm.clientWidth) return;
    let size = parseFloat(getComputedStyle(nm).fontSize);
    const floor = size * 0.8;
    while (nm.scrollWidth > nm.clientWidth && size > floor) { size -= 0.5; nm.style.fontSize = size + 'px'; }
  }
  const fact = (l, v) => `<span>${l} <b>${esc(v)}</b></span>`;
  function facts(t) {
    const out = [fact('Need', n(t.qty))];
    if (covered(t)) out.push(fact('Already covered', n(covered(t))));
    out.push(fact('In stock', n(t.have)));
    if (t.coming) out.push(fact('Building', n(t.coming)));
    if (t.run && t.run.length) out.push(`<span>Done <b data-job-at="${Math.max(...t.run.map(j => j[1]))}"></b></span>`);
    out.push(fact(t.kind === 'buy' ? 'To buy' : 'To make', n(t.short)));
    if (t.kind === 'buy') out.push(fact('Price', isk(t.price) + ' · ' + t.src), fact('Costs', isk(t.price * t.short)));
    if (t.where) out.push(fact(t.act === 'reaction' ? 'Reacted in' : 'Built in', t.where));
    if (t.who.length) out.push(fact('By', t.who.join(', ')));
    if (finals.length > 1 && t.kind !== 'final') {
      for (const f of finals) { const s = t.share[String(T[f].id)]; if (s) out.push(fact(T[f].name, n(s))); }
    }
    return out.join('');
  }

  // A row of tiles; an open tile's panel sits under the line the tile is on. Which line that
  // is can only be told once everything around it is on the page (a column narrows when the
  // next one is added beside it), so open panels wait in a queue until the tree is laid out.
  const waiting = [];
  // What still needs you comes first, then what is running, then what is settled, each under
  // its own small heading. A row all in one state has nothing to sort and gets no heading, so
  // a build just started looks as it always did; a few left among many done are lit.
  const GROUPS = [['todo', 'Still to do'], ['jobs', 'Building'], ['stock', 'Ready']];
  const group = key => { const s = T[key].state; return s === 'stock' || s === 'jobs' ? s : 'todo'; };
  function row(host, items, base, f, animate) {
    host.classList.add('pn-row');
    const packs = GROUPS.map(([g, label]) => [g, label, items.filter(([key]) => group(key) === g)]).filter(p => p[2].length);
    const split = packs.length > 1 && items.length > 5;
    const left = packs.length && packs[0][0] === 'todo' ? packs[0][2].length : 0;
    host.classList.toggle('is-few', split && left > 0 && left * 3 <= items.length);
    const els = [];
    for (const [g, label, of] of packs) {
      if (split) { const h = document.createElement('div'); h.className = 'pn-grp g-' + g; h.innerHTML = `<span>${label} <b>${of.length}</b></span>`; host.append(h); }
      for (const [key, qty] of split ? of : []) els.push(host.appendChild(tile(key, base + '/' + key, qty)));
    }
    if (!split) for (const [key, qty] of items) els.push(host.appendChild(tile(key, base + '/' + key, qty)));
    requestAnimationFrame(() => els.forEach(fitName));
    for (const el of els) if (st.open.has(el.dataset.path)) waiting.push([host, el, f, animate === el.dataset.path]);
  }
  function settle() { while (waiting.length) sub(...waiting.shift()); }
  function sub(host, el, f, animate) {
    const t = T[el.dataset.key], path = el.dataset.path;
    const mates = [...host.children].filter(x => x.classList.contains('pn-tile') && x.offsetTop === el.offsetTop);
    const box = document.createElement('div');
    box.className = 'pn-sub' + (animate ? ' is-in' : ''); box.dataset.of = path;
    box.innerHTML = `<div class="pn-sub-i"><div class="pn-sub-b"><div class="pn-sub-h"><img class="ore-ic" src="/img/types/${t.id}/icon?size=64" width="22" height="22" alt="" loading="lazy" data-img-broken="hide"><b>${esc(t.name)}</b>
      <button type="button" class="ore-chip pn-sub-x" data-change>Change</button><button type="button" class="ore-chip dim pn-sub-c" data-close aria-label="Close ${esc(t.name)}">Close</button>
      <span class="pn-facts">${facts(t)}</span></div><div data-kids></div></div></div>`;
    mates[mates.length - 1].after(box);
    if (window.cmassTimes) window.cmassTimes.apply(box);
    // a notch on the panel's top edge, under the tile it belongs to
    box.style.setProperty('--at', (el.offsetLeft + el.offsetWidth / 2 - box.offsetLeft) + 'px');
    const kids = $('[data-kids]', box);
    if (t.ins.length) {
      // what this item takes of each input; with one product picked, that product's part of it
      const scale = f && t.kind !== 'final' && t.qty ? (t.share[String(T[f].id)] || 0) / t.qty : 1;
      const own = t.kind === 'final' ? key => t.takes[key] || 0 : key => Math.round((t.takes[key] || 0) * scale);
      row(kids, t.ins.filter(k => T[k]).map(k => [k, own(k)]), path, f, false);
    } else { kids.remove(); box.classList.add('is-bare'); }
    if (animate) requestAnimationFrame(() => requestAnimationFrame(() => box.classList.remove('is-in')));
  }

  function draw(animate) {
    closeMenu();
    tree.textContent = '';
    waiting.length = 0;
    paint(animate);
    settle();
    if (window.cmassTimes) window.cmassTimes.apply(tree);          // countdowns and the filling bars
  }
  function paint(animate) {
    for (const b of document.querySelectorAll('#pn-view [data-view]')) b.setAttribute('aria-pressed', b.dataset.view === st.view ? 'true' : 'false');
    $('#pn-view').hidden = finals.length < 2;
    const column = (f, keys, one) => {
      const col = document.createElement('section'); col.className = 'pn-col';
      col.innerHTML = '<div class="pn-top"></div><div class="pn-bus"></div><div></div>';
      const top = tile(f, f, T[f].qty);
      if (keys.length === T[f].ins.filter(k => T[k]).length) top.classList.add('is-whole');   // all it takes is right below
      $('.pn-top', col).append(top);
      tree.lastElementChild.append(col);
      const host = col.lastElementChild;
      if (keys.length) row(host, keys.map(k => [k, T[f].takes[k] || 0]), 'c' + f, one ? f : null, animate);
      else host.outerHTML = '<span class="pn-none">Nothing only this one takes</span>';
    };
    if (st.view === 'one' && finals.length > 1) {
      // every product as a tile; the picked one is lit and everything it takes hangs under it
      const f = st.which, one = document.createElement('section');
      one.className = 'pn-col pn-one';
      one.innerHTML = '<div class="pn-strip" role="tablist" aria-label="Product"></div><div class="pn-bus"></div><div></div>';
      tree.append(one);
      for (const k of finals) {
        const el = tile(k, 'p' + k, T[k].qty);
        el.classList.add('is-pick'); el.classList.toggle('is-picked', k === f);
        el.setAttribute('role', 'tab'); el.setAttribute('aria-selected', k === f ? 'true' : 'false'); el.removeAttribute('aria-expanded');
        $('.pn-strip', one).append(el);
      }
      const keys = T[f].ins.filter(k => T[k]);
      if (keys.length) row(one.lastElementChild, keys.map(k => [k, T[f].takes[k] || 0]), 'c' + f, f, animate);
      return;
    }
    const cols = document.createElement('div'); cols.className = 'pn-cols'; tree.append(cols);
    if (finals.length < 2) {
      column(finals[0], T[finals[0]].ins.filter(k => T[k]), false);
      return;
    }
    // Everything together: under each product what only it takes; then what some share and
    // what all of them take, added up once.
    const users = {};
    for (const f of finals) for (const k of T[f].ins) if (T[k]) (users[k] = users[k] || []).push(f);
    for (const f of finals) column(f, T[f].ins.filter(k => T[k] && users[k].length === 1), false);
    const band = (title, keys, note) => {
      if (!keys.length) return;
      const sec = document.createElement('section'); sec.className = 'pn-band';
      sec.innerHTML = `<h3>${esc(title)} <span>${esc(note)}</span></h3><div></div>`;
      tree.append(sec);
      row(sec.lastElementChild, keys.map(k => [k, T[k].qty]), 'g', null, animate);
    };

    const all = Object.keys(users);
    const some = all.filter(k => users[k].length > 1 && users[k].length < finals.length);
    const every = all.filter(k => users[k].length === finals.length);
    band('Shared by some', some, `${some.length} items · totals for the products that take them`);
    band(`Rolled up for all ${finals.length}`, every, `${every.length} items · one total each`);
  }

  // ---- open and close
  function toggle(el) {
    const path = el.dataset.path;
    if (el.classList.contains('is-pick')) {            // the product row of "one at a time"
      if (el.dataset.key !== st.which) { st.which = el.dataset.key; save(); draw(false); }
      return;
    }
    if (el.classList.contains('is-whole')) return;
    // a product among the others: a click shows it alone, with everything it takes
    if (el.classList.contains('k-final')) { st.view = 'one'; st.which = el.dataset.key; st.open.clear(); save(); draw(false); return; }
    if (st.open.has(path)) {
      for (const p of [...st.open]) if (p === path || p.startsWith(path + '/')) st.open.delete(p);
      save();
      const box = [...tree.querySelectorAll('.pn-sub')].find(b => b.dataset.of === path);
      el.classList.remove('is-open'); el.setAttribute('aria-expanded', 'false');
      if (box) { box.classList.add('is-in'); setTimeout(() => box.remove(), 190); }
      return;
    }
    st.open.add(path); save();
    el.classList.add('is-open'); el.setAttribute('aria-expanded', 'true');
    sub(el.parentElement, el, el.closest('.pn-one') ? st.which : null, true);
    settle();
  }

  // ---- the change menu: the app's own choices, one click each
  let menu = null;
  function closeMenu() {
    if (!menu) return;
    const of = document.querySelector('.pn-tile.is-menu, .pl-mv.is-menu'); if (of) of.classList.remove('is-menu');
    menu.remove(); menu = null;
  }
  // every made part under an item, each once (what "with its parts" moves)
  function under(t, seen = new Set()) {
    for (const k of t.ins || []) {
      const d = T[k];
      if (!d || seen.has(d) || d.kind === 'buy') continue;
      seen.add(d); under(d, seen);
    }
    return [...seen];
  }
  function openMenu(el, x, y) {
    closeMenu();
    const t = T[el.dataset.key];
    const opt = (label, on, post, note = '', cls = '') =>
      `<button type="button" class="pn-opt" role="menuitemradio" aria-checked="${on ? 'true' : 'false'}" data-post='${esc(JSON.stringify(post))}'>${esc(label)}${note ? `<small class="${cls}">${esc(note)}</small>` : ''}</button>`;
    const step = '/industry/manufacturing/step/' + t.id;
    let h = `<div class="pn-menu-h"><b>${esc(t.name)}</b><span>Need ${n(t.qty)}${covered(t) ? ` · covered ${n(covered(t))}` : ''} · have ${n(t.have)} · short ${n(t.short)}</span></div>`;
    // An entry that opens a second menu beside it (hover, or a click): the choices behind it stay out of the way.
    const fly = (label, on, note, inner, cls = '') =>
      `<div class="pn-fly"><button type="button" class="pn-opt pn-more" role="menuitem" aria-haspopup="true" aria-checked="${on ? 'true' : 'false'}">${esc(label)}${note ? `<small class="${cls}">${esc(note)}</small>` : ''}<i class="pn-chev" aria-hidden="true">›</i></button><div class="pn-flyout" role="menu">${inner}</div></div>`;
    const sign = v => (v > 0 ? '+' : '−') + isk(Math.abs(v));
    if (t.kind !== 'final') {
      const buying = t.kind === 'buy';
      const src = (SOURCES.find(x => x[0] === t.source) || [])[1] || t.src;
      const prices = on => SOURCES.map(([v, label]) => opt(label, on && t.source === v && !t.fixed, [step, { source: v }])).join('');
      if (t.made && !t.never) {
        h += opt(t.act === 'reaction' ? 'React' : 'Build', !buying, [step, { buy: '0' }]);
        h += fly('Buy', buying, buying ? (t.fixed ? 'fixed price' : src) : '', prices(buying));
        if (!buying) {
          // How many: make more of this part than the build needs, in the same job; the rest is sold or kept
          const own = t.qty - (t.more || 0);
          h += '<div class="pn-menu-l">Quantity</div>' + opt('Job Requirement: ' + n(own), !t.more, [step, { make: '' }]);
          h += `<div class="pn-make"><span>Make</span><input type="number" class="pn-make-q" min="${own + 1}" value="${t.more ? t.qty : ''}" placeholder="${own + 1}+" aria-label="How many to make in all"><span>in all</span><button type="button" class="pn-opt pn-make-b">Set</button></div>`;
          if (t.more) {
            // The extra units are made to be sold: say at what price, so the profit counts them
            const how = t.spare || 'jbv';
            h += fly(SPARE_NOW[how], false, `${n(t.more)} spare`,
              SPARES.map(([v, label]) => opt(label, how === v, [step, { spare: v }])).join(''));
          }
        }
      } else {
        h += '<div class="pn-menu-l">Priced at</div>';
        // Automatic: its category's price, and the Fountain market by itself when that
        // covers all of it for less. The rest pin the item to one price.
        h += opt('Automatic', !t.own && !t.fixed, [step, { source: 'auto' }], t.own ? '' : t.src, t.home_auto ? 'pos' : '');
        h += fly('Other', t.own && !t.fixed, t.own ? src : '', prices(t.own));
      }
      if (t.fixed) h += `<a class="pn-menu-n" href="/industry/build/prices">Fixed buy price · ${isk(t.price)}</a>`;
      else if (t.never) h += '<a class="pn-menu-n" href="/industry/build/settings#st-buying">Never build list</a>';
    }
    if (t.kind === 'final') {
      h += '<div class="pn-menu-l">Sold by</div>';
      for (const [v, label] of CHANNELS) h += opt(label, t.chan === v, ['/industry/manufacturing/sale-channel', { type_id: t.id, channel: v }]);
    }
    if (t.hubs.length) {
      // Where it is built now, ticked; every other hub is one step away, with its index and
      // what it changes once the jump fuel to carry things there and back is paid (the jobs,
      // fuel and trips behind that are the Haul step's to show, not this menu's).
      h += `<div class="pn-menu-l">${t.act === 'reaction' ? 'React in' : 'Build in'}</div>`;
      const line = o => {
        const idx = o.no_idx ? 'no index' : (o.idx * 100).toFixed(2) + '%';
        const note = idx + (o.cur ? '' : ' · ' + (!o.ok ? 'no structure' : Math.abs(o.net) < 0.5 ? 'same cost' : sign(o.net)));
        // A hub this item cannot be built in is shown with what it would change, not offered:
        // a compare-only hub (Settings › Hubs), or the supers' hub for anything but a super.
        if (!o.cur && (o.plan || o.sup)) return `<a class="pn-menu-n" href="/industry/build/settings#hubs">${esc(o.name)} · ${note} · ${o.plan ? 'monthly window · compare only' : 'supers only'}</a>`;
        const row = opt(o.name, o.cur, ['/industry/manufacturing/build-in', { type_id: t.id, system_id: o.home ? '' : o.id }], note, !o.cur && o.ok && o.net < -0.5 ? 'pos' : '');
        // ...and the same with every part under it that this hub can make: one click moves the lot
        const kids = under(t).filter(d => d.hubs.some(x => x.id === o.id && x.ok && !x.plan && !x.sup && !x.cur));
        if (!kids.length || !o.ok) return row;
        return `<div class="pn-split">${row}<button type="button" class="pn-opt pn-kids" role="menuitem" aria-label="${esc(o.name)}, with its ${kids.length} parts" data-post='${esc(JSON.stringify(['/industry/manufacturing/build-in', { type_id: t.id, system_id: o.home ? '' : o.id, kids: kids.map(d => d.id).join(',') }]))}'>+ ${kids.length} part${kids.length === 1 ? '' : 's'}</button></div>`;
      };
      const rest = t.hubs.filter(o => !o.cur), best = rest.filter(o => o.ok && !o.plan && !o.sup && o.net < -0.5).sort((a, b) => a.net - b.net)[0];
      h += t.hubs.filter(o => o.cur).map(line).join('');
      if (rest.length) h += fly('Other', false, best ? sign(best.net) : '', rest.map(line).join(''), best ? 'pos' : '');
    }
    if (t.who_opts.length) {
      // Automatic, or one pilot from a short list you narrow by typing (never a wall of names)
      const mine = t.who_opts.find(o => o.id === t.picked);
      h += '<div class="pn-menu-l">Built by</div>' + opt('Automatic', !t.picked, ['/industry/manufacturing/assign', { type_id: t.id, character_id: '' }], t.picked ? '' : t.who.slice(0, 2).join(', '));
      if (mine) h += opt(mine.name, true, ['/industry/manufacturing/assign', { type_id: t.id, character_id: mine.id }]);
      h += `<div class="pn-who"><input type="search" class="pn-who-q" placeholder="Search.." aria-label="Search the pilots who can ${t.act === 'reaction' ? 'react' : 'build'} it" autocomplete="off"><div class="pn-who-l" role="group" hidden></div></div>`;
    }
    menu = document.createElement('div');
    menu.className = 'pn-menu'; menu.setAttribute('role', 'menu'); menu.innerHTML = h;
    menu.dataset.path = el.dataset.path;
    root.append(menu);
    // the second menus open to the right, or to the left when the edge of the window is near
    requestAnimationFrame(() => { if (menu && menu.getBoundingClientRect().right + 250 > innerWidth) menu.classList.add('to-left'); });
    const mk = menu.querySelector('.pn-make-q');
    if (mk) {
      const b = menu.querySelector('.pn-make-b');
      const set = () => { b.dataset.post = JSON.stringify([step, { make: mk.value }]); };
      mk.addEventListener('input', set); set();
      mk.addEventListener('keydown', e => { if (e.key === 'Enter' && mk.value) { e.preventDefault(); send(b); } });
    }
    const q = menu.querySelector('.pn-who-q');
    if (q) {
      const list = menu.querySelector('.pn-who-l');
      const fill = () => {
        const hits = t.who_opts.filter(o => o.id !== t.picked).map(o => [fuzzy(q.value.trim(), o.name), o]).filter(x => x[0] > 0)
          .sort((a, b) => b[0] - a[0] || a[1].name.localeCompare(b[1].name));
        list.innerHTML = hits.map(([, o]) => opt(o.name, false, ['/industry/manufacturing/assign', { type_id: t.id, character_id: o.id }])).join('')
          || '<div class="pn-menu-n">No pilot matches</div>';
        list.scrollTop = 0;
      };
      // the list stays shut until the box is clicked or typed in
      const show = () => { list.hidden = false; fill(); };
      q.addEventListener('input', show);
      q.addEventListener('focus', show);
      q.addEventListener('click', show);
      q.addEventListener('keydown', e => {
        const first = list.querySelector('.pn-opt');
        if (e.key === 'Enter' && first) { e.preventDefault(); send(first); }
        else if (e.key === 'ArrowDown' && first) { e.preventDefault(); first.focus(); }
      });
    }
    el.classList.add('is-menu');
    // inside the page, never off the screen
    const r = root.getBoundingClientRect(), w = menu.offsetWidth, hh = menu.offsetHeight;
    const left = Math.max(8, Math.min(x, innerWidth - w - 12)), top = Math.max(8, Math.min(y, innerHeight - hh - 12));
    if (getComputedStyle(root).position === 'static') root.style.position = 'relative';
    menu.style.left = (left - r.left) + 'px'; menu.style.top = (top - r.top) + 'px';
    const first = menu.querySelector('.pn-opt[aria-checked="true"]') || menu.querySelector('.pn-opt');
    if (first) first.focus({ preventScroll: true });
  }
  function send(btn) {
    if (btn.getAttribute('aria-checked') === 'true') { closeMenu(); return; }
    const [url, fields] = JSON.parse(btn.dataset.post);
    const body = new FormData(); body.append('csrf', csrf);
    for (const [k, v] of Object.entries(fields)) body.append(k, v);
    const of = tree.querySelector('.pn-tile.is-menu'); if (of) of.classList.add('is-saving');
    closeMenu(); save(); mem.set('pn-y', window.scrollY);
    fetch(url, { method: 'POST', body, headers: { 'X-Requested-With': 'fetch' }, credentials: 'same-origin' })
      .then(() => location.reload());
  }

  // ---- events
  tree.addEventListener('click', e => {
    const dots = e.target.closest('.pn-dots'), change = e.target.closest('[data-change]'), shut = e.target.closest('[data-close]');
    if (shut) {
      const of = shut.closest('.pn-sub').dataset.of, el = [...tree.querySelectorAll('.pn-tile')].find(x => x.dataset.path === of);
      if (el) { toggle(el); el.focus({ preventScroll: true }); }
      e.stopPropagation(); return;
    }
    if (dots) { const r = dots.getBoundingClientRect(); openMenu(dots.closest('.pn-tile'), r.left, r.bottom + 4); e.stopPropagation(); return; }
    if (change) {
      const of = change.closest('.pn-sub').dataset.of, el = [...tree.querySelectorAll('.pn-tile')].find(x => x.dataset.path === of);
      const r = change.getBoundingClientRect();
      if (el) openMenu(el, r.right - 280, r.bottom + 4);
      e.stopPropagation(); return;
    }
    const el = e.target.closest('.pn-tile');
    if (el) toggle(el);
  });
  tree.addEventListener('contextmenu', e => {
    const el = e.target.closest('.pn-tile');
    if (!el) return;
    e.preventDefault(); openMenu(el, e.clientX, e.clientY);
  });
  // Where to build: an item moved by you takes the same menu (right-click, or its dots)
  const where = document.getElementById('pl-where');
  if (where) {
    where.addEventListener('click', e => {                 // a long "Moved by you": the rest of it
      const b = e.target.closest('.pl-w-all'); if (!b) return;
      where.querySelectorAll('.pl-w-more').forEach(r => { r.hidden = false; });
      b.closest('tr').remove();
    });
    const at = e => {
      const el = e.target.closest('.pl-mv[data-item]');
      if (!el || (e.type === 'click' && !e.target.closest('.pl-mv-m'))) return;
      const key = T[el.dataset.item] ? el.dataset.item : 'f' + el.dataset.item;
      if (!T[key]) return;
      e.preventDefault(); e.stopPropagation();
      el.dataset.key = key; el.dataset.path = '';
      const r = el.getBoundingClientRect();
      openMenu(el, e.type === 'click' ? r.left : e.clientX, e.type === 'click' ? r.bottom + 4 : e.clientY);
    };
    where.addEventListener('contextmenu', at);
    where.addEventListener('click', at);
  }
  tree.addEventListener('keydown', e => {
    const el = e.target.closest('.pn-tile');
    if (!el || e.target !== el) return;
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(el); }
    else if (e.key === 'ContextMenu' || (e.key === 'F10' && e.shiftKey)) { e.preventDefault(); const r = el.getBoundingClientRect(); openMenu(el, r.left, r.bottom + 4); }
  });
  root.addEventListener('click', e => {
    const b = e.target.closest('.pn-menu .pn-opt');
    if (b && b.classList.contains('pn-more')) {      // a touch or a click: open its second menu, and close the others
      const f = b.parentElement, was = f.classList.contains('is-open');
      menu.querySelectorAll('.pn-fly.is-open').forEach(x => x.classList.remove('is-open'));
      f.classList.toggle('is-open', !was);
      return;
    }
    if (b) { send(b); return; }
    const v = e.target.closest('#pn-view [data-view]');
    if (v && v.dataset.view !== st.view) { st.view = v.dataset.view; st.open.clear(); save(); draw(false); }   // the other view starts with nothing open
  });
  document.addEventListener('click', e => { if (menu && !menu.contains(e.target) && !e.target.closest('.pn-dots, [data-change], .pl-mv-m')) closeMenu(); });
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if (menu) { const p = menu.dataset.path; closeMenu(); const el = [...tree.querySelectorAll('.pn-tile')].find(x => x.dataset.path === p); if (el) el.focus(); }
  });
  let timer = 0, width = innerWidth;
  addEventListener('resize', () => { clearTimeout(timer); timer = setTimeout(() => { if (innerWidth !== width) { width = innerWidth; draw(false); } }, 150); });

  draw(false);
  const y = mem.get('pn-y', null);
  if (y !== null) { mem.set('pn-y', null); window.scrollTo(0, y); }
})();

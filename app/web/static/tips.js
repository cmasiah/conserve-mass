// Hover text for every page, floated above everything so no table, card or scroll box can
// clip or cover it.
//  - [data-tip]: one floating label (replaces the old CSS ::after tooltips). With
//    data-tip-head="Title" and/or data-tip-rows='[["Label","value","note"], ...]' (JSON; the
//    note is optional) it is drawn as a full hover card: title, label/value rows, then the
//    data-tip text as a closing line. The same card everywhere, without per-row markup.
//    data-tip-when="nav-mini": shown only while <body> has that class (the menu as icons).
//    data-tip-side="top" (on it or a parent): the card opens above it, not below; "right": beside it.
//  - title="" and .wb > .wb-tip: turned into [data-tip] on the way in, so the browser's own
//    tooltip never shows and every hover on every page is the same card.
//  - .tip > .tip-body: the richer hover cards, copied into a layer on top of the page, keeping
//    the page's look (the .hud / .ore-hud classes and the .tip's own classes come along).
(() => {
  const root = document.documentElement;
  root.classList.add('ftips');
  const GAP = 8;
  // A modal dialog sits above the whole page, z-index or not: hovers for things inside one
  // are put inside it too, or they would open underneath.
  const hostOf = el => el.closest('dialog[open]') || document.body;
  const into = (node, host) => { if (node.parentNode !== host) host.appendChild(node); };

  function place(box, r, side) {
    const w = box.offsetWidth, h = box.offsetHeight;
    let x, y;
    if (side === 'right') {
      x = r.right + GAP; y = r.top + r.height / 2 - h / 2;
      if (x + w > innerWidth - GAP) x = r.left - w - GAP;
    } else if (side === 'top') {
      // above the thing, so what hangs under it (a tree's next row) stays in view
      x = r.left + r.width / 2 - w / 2; y = r.top - h - GAP;
      if (y < GAP && r.bottom + GAP + h <= innerHeight - GAP) y = r.bottom + GAP;
    } else {
      x = side === 'left-edge' ? r.right - w : side === 'start' ? r.left : r.left + r.width / 2 - w / 2;
      y = r.bottom + GAP;
      if (y + h > innerHeight - GAP && r.top - h - GAP > GAP) y = r.top - h - GAP;
    }
    x = Math.max(GAP, Math.min(x, innerWidth - w - GAP));
    y = Math.max(GAP, Math.min(y, innerHeight - h - GAP));
    box.style.left = x + 'px'; box.style.top = y + 'px';
  }

  // ---- [data-tip] labels
  let label = null, labelFor = null;
  function showLabel(t) {
    if (!label) { label = document.createElement('div'); label.className = 'ftip'; label.setAttribute('role', 'tooltip'); }
    // data-tip-when="class": only while the page is in that state. The menu's items name
    // themselves when it is shrunk to icons, and say nothing when their label is right there.
    if (t.dataset.tipWhen && !document.body.classList.contains(t.dataset.tipWhen)) return hideLabel();
    const text = t.dataset.tip || '', head = t.dataset.tipHead || '';
    let rows = [];
    if (t.dataset.tipRows) { try { rows = JSON.parse(t.dataset.tipRows) || []; } catch (_) { rows = []; } }
    // data-tip-at='[[label, epoch],...]': those moments first, as dates in the reader's own time zone
    if (t.dataset.tipAt && window.cmassTimes) rows = JSON.parse(t.dataset.tipAt).map(([k, at]) => [k, window.cmassTimes.date(at), '']).concat(rows);
    // data-tip-time='[[start,end],...]': the card opens with those jobs' percentage and finish, and ends in their bar and the time left
    let bar = '';
    if (t.dataset.tipTime && window.cmassTimes) {
      const jobs = JSON.parse(t.dataset.tipTime);
      rows = window.cmassTimes.rows(jobs).concat(rows);
      bar = `<div class="ftip-bar"><i style="width:${window.cmassTimes.pct(jobs).toFixed(1)}%"></i><b>${window.cmassTimes.rest(jobs)}</b></div>`;
    }
    if (!text && !head && !rows.length) return hideLabel();
    into(label, hostOf(t));
    labelFor = t;
    if (head || rows.length) {
      const esc = window.cmassEsc || (v => String(v));
      const notes = rows.some(r => r[2] != null && r[2] !== '');
      label.innerHTML = (head ? `<div class="ftip-head">${esc(head)}</div>` : '') +
        (rows.length ? `<div class="ftip-rows${notes ? ' has-notes' : ''}">${rows.map(r => `<span>${esc(r[0])}</span><b>${r[3] && r[3] !== 'note-pos' ? `<i class="ftip-pill ${esc(r[3])}">${esc(r[1] == null ? '' : r[1])}</i>` : esc(r[1] == null ? '' : r[1])}</b>` +
          (notes ? `<i${r[3] === 'note-pos' ? ' class="pos"' : ''}>${esc(r[2] == null ? '' : r[2])}</i>` : '')).join('')}</div>` : '') +
        (text ? `<div class="ftip-foot">${esc(text)}</div>` : '') + bar;
      label.classList.add('ftip-rich');
    } else {
      label.textContent = text;
      label.classList.remove('ftip-rich');
    }
    label.classList.add('ftip-card');            // every hover wears the card frame (the Slots look)
    const acc = getComputedStyle(t).getPropertyValue('--accent').trim() || getComputedStyle(t).getPropertyValue('--amber').trim();
    label.style.borderLeftColor = acc || '';
    label.classList.add('on');
    place(label, t.getBoundingClientRect(), t.closest('.dock-tab, [data-tip-side="right"]') ? 'right'
          : t.closest('[data-tip-side="top"]') ? 'top' : 'center');
  }
  function hideLabel() { if (label) label.classList.remove('on'); labelFor = null; }

  // ---- .tip hover cards
  let layer = null, cardFor = null;
  function showCard(tip) {
    const body = tip.querySelector(':scope > .tip-body'); if (!body) return;
    if (!layer) { layer = document.createElement('div'); layer.className = 'tip-layer'; layer.setAttribute('aria-hidden', 'true'); }
    into(layer, hostOf(tip));
    const scope = tip.closest('.hud, .ore-hud');
    layer.className = 'tip-layer' + (scope ? ' ' + scope.className : '');
    const holder = document.createElement('span');
    holder.className = (tip.dataset.tipClass || tip.className) + ' tip-held';   // data-tip-class: a card on a tile, without the tile's own look
    const copy = body.cloneNode(true);
    copy.classList.add('tip-fixed', 'tip-shown');
    holder.appendChild(copy);
    layer.replaceChildren(holder);
    cardFor = tip;
    place(copy, tip.getBoundingClientRect(), body.classList.contains('tip-left') ? 'left-edge' : 'start');
  }
  function hideCard() { if (layer) layer.replaceChildren(); cardFor = null; }

  // The site's one hover: a browser title="" (its plain grey box) and the older in-place
  // .wb-tip labels become this card the moment they are pointed at. A title set again later
  // (a toggled button) is picked up again the same way.
  function adopt(el) {
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
      const t = n.getAttribute('title');
      if (t && !(n instanceof SVGElement) && n.tagName !== 'IFRAME') { n.dataset.tip = t; n.removeAttribute('title'); }
      const wb = (n.classList.contains('wb') || n.classList.contains('pi-ready')) && n.querySelector(':scope > .wb-tip');
      if (wb && !n.dataset.tip) n.dataset.tip = wb.textContent.trim();
    }
  }

  function over(e) {
    const el = e.target.closest ? e.target : null; if (!el) return;
    adopt(el);
    let tip = el.closest('.tip');
    const own = el.closest('button[data-tip]');
    if (tip && own && tip.contains(own)) tip = null;          // a button inside a card says what it does
    if (tip && tip !== cardFor && tip.querySelector(':scope > .tip-body')) showCard(tip);
    else if (!tip && cardFor) hideCard();
    let t = el.closest('[data-tip], [data-tip-head], [data-tip-rows], [data-tip-time]');
    if (t && cardFor && (cardFor.contains(t) || t.contains(cardFor))) t = null;   // the card already says it
    if (t && t !== labelFor) showLabel(t);
    else if (!t && labelFor) hideLabel();
  }
  document.addEventListener('mouseover', over);
  document.addEventListener('focusin', over);
  document.addEventListener('mouseout', e => {
    if (e.relatedTarget && e.relatedTarget.closest) return;      // moving to another element: mouseover decides
    hideLabel(); hideCard();
  });
  document.addEventListener('focusout', e => { if (!e.relatedTarget) { hideLabel(); hideCard(); } });
  addEventListener('scroll', () => { hideLabel(); hideCard(); }, true);
  document.addEventListener('click', e => { if (labelFor && !labelFor.isConnected) hideLabel(); if (cardFor && !cardFor.isConnected) hideCard(); });
})();

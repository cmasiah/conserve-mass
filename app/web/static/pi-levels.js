/* P0 to P4 in front of every planetary good, on every page: in tables, tiles, hover cards and what
   a script draws later. The mark is drawn by CSS from data-p, so what you copy, search or sort by
   stays the plain name. The names come from the game's own data (#pi-levels in base.html). */
(() => {
  const src = document.getElementById('pi-levels'); if (!src) return;
  const P = JSON.parse(src.textContent), names = Object.keys(P); if (!names.length) return;
  const any = names.sort((a, b) => b.length - a.length).map(n => n.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|');
  // A name on its own, in a list, or beside a number or "Restart". Never a word of a longer name (Oxygen Isotopes).
  const find = new RegExp('(^\\s*|[,+·×(/:]\\s*|\\d\\s+|\\b(?:Restart|Bring)\\s+)(' + any + ')(?=\\s*$|\\s*[,+·×)/]|\\s+[\\d≈])', 'g');
  const SKIP = 'pi-p, script, style, textarea, select, svg, [contenteditable]';
  const mark = t => {
    const text = t.data; if (text.length < 4 || text.length > 400 || !t.parentElement || t.parentElement.closest(SKIP)) return;
    find.lastIndex = 0;
    let m, at = 0, out = null;
    while ((m = find.exec(text))) {
      const i = m.index + m[1].length, e = document.createElement('pi-p');
      e.dataset.p = 'P' + P[m[2]]; e.textContent = m[2];
      (out = out || document.createDocumentFragment()).append(text.slice(at, i), e); at = i + m[2].length;
    }
    if (out) { out.append(text.slice(at)); t.replaceWith(out); }
  };
  const walk = root => {
    if (root.nodeType === 3) { mark(root); return; }
    if (root.nodeType !== 1 || root.closest(SKIP)) return;
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT), all = [];
    while (w.nextNode()) all.push(w.currentNode);
    all.forEach(mark);
  };
  walk(document.body);
  new MutationObserver(list => { for (const m of list) m.addedNodes.forEach(walk); }).observe(document.body, { childList: true, subtree: true });
})();

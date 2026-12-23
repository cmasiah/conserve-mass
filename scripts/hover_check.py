"""Hover check: point at everything that has a hover card on saved pages and list any card whose
text runs out of its box, or that doesn't fit the window. Run after changing a hover:

    python scripts/hover_check.py page.html [more.html ...] [--long]

--long also swaps very long names into the cards, so a page passes with real data and not only
with short test names. The pages are saved copies (e.g. from a test client) with /static/ as
served; it is pointed at the files here. Needs Playwright. Exit code 1 if anything spills."""
import argparse
import sys
from pathlib import Path

STATIC = (Path(__file__).resolve().parents[1] / "app/web/static").as_uri() + "/"
LONG = "Odebeinn V - Moon 5 - Kaalakiota Corporation Factory"

JS = """([long, LONG]) => {
  const words = s => /[A-Za-z]{3}/.test(s);
  if (long) {
    for (const el of document.querySelectorAll('[data-tip-rows]')) {
      try { el.dataset.tipRows = JSON.stringify(JSON.parse(el.dataset.tipRows).map((r, i) =>
        [r[0], i % 2 ? LONG : String(r[1]) + ' 1,234,567,890', i % 3 ? (r[2] || '') : LONG])); } catch (_) { /* not rows */ }
    }
    for (const b of document.querySelectorAll('.tip-body')) {
      const w = document.createTreeWalker(b, NodeFilter.SHOW_TEXT); const t = [];
      while (w.nextNode()) t.push(w.currentNode);
      for (const n of t) if (words(n.data) && n.data.trim().length > 5 && !n.parentElement.closest('.tip-head, button, style, script')) n.data = LONG;
    }
  }
  const out = [], seen = new Set();
  let n = 0;
  const check = (box, from) => {
    n++;
    const r = box.getBoundingClientRect();
    if (!r.width) return;
    let worst = 0, text = '';
    const w = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
    while (w.nextNode()) {
      const node = w.currentNode; if (!node.data.trim()) continue;
      let clip = r, p = node.parentElement;                    // cut with an ellipsis on purpose: judged by its own box
      for (; p && p !== box; p = p.parentElement) if (getComputedStyle(p).overflowX !== 'visible') { clip = null; break; }
      if (!clip) continue;
      const g = document.createRange(); g.selectNodeContents(node);
      for (const q of g.getClientRects()) {
        const o = Math.max(q.right - r.right, r.left - q.left, q.bottom - r.bottom, r.top - q.top);
        if (o > worst) { worst = o; text = node.data.trim().slice(0, 50); }
      }
    }
    const off = Math.max(r.right - innerWidth, -r.left, r.bottom - innerHeight, -r.top);
    const cls = box.className.replace(/tip-(fixed|shown)|\\bon\\b/g, '').trim();
    if (worst > 1) out.push(`${from} [${cls}] text ${worst.toFixed(0)}px outside its card: "${text}"`);
    else if (off > 1) out.push(`${from} [${cls}] ${off.toFixed(0)}px outside the window`);
  };
  for (const el of document.querySelectorAll('[data-tip], [data-tip-head], [data-tip-rows], [title], .wb, .pi-ready, .tip')) {
    const key = (el.dataset.tipHead || '') + '|' + (el.dataset.tipRows || '') + '|' + (el.dataset.tip || el.title || '') + '|' +
      (el.classList.contains('tip') || el.classList.contains('wb') ? el.textContent : '');
    if (seen.has(key)) continue;
    seen.add(key);
    document.body.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }));
    el.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }));
    const name = el.tagName.toLowerCase() + '.' + String(el.className.baseVal ?? el.className).trim().split(/\\s+/).join('.');
    const label = document.querySelector('.ftip.on'); if (label) check(label, name);
    const card = document.querySelector('.tip-layer .tip-body.tip-shown'); if (card) check(card, name);
  }
  return [n, out];
}"""


def main(paths: list[str], long: bool, widths: list[int]) -> int:
    from playwright.sync_api import sync_playwright
    bad = cards = 0
    with sync_playwright() as p:
        b = p.chromium.launch()
        for w in widths:
            pg = b.new_page(viewport={"width": w, "height": 900})
            pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith("file:") else r.abort())
            for path in paths:
                src = Path(path).read_text()
                if "<html" not in src[:600].lower():
                    print(f"{path}: not a whole page, skipped")
                    continue
                tmp = Path(path).with_suffix(".hover.html")
                tmp.write_text(src.replace('"/static/', f'"{STATIC}'))
                try:
                    pg.goto(tmp.as_uri(), wait_until="domcontentloaded")
                    n, out = pg.evaluate(JS, [long, LONG])
                finally:
                    tmp.unlink()
                cards += n
                bad += len(out)
                for line in out:
                    print(f"[{w}px] {Path(path).name}: {line}")
        b.close()
    print(f"{bad} of {cards} hovers spill" if bad else f"All {cards} hovers fit.")
    return 1 if bad else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("pages", nargs="+")
    ap.add_argument("--long", action="store_true")
    ap.add_argument("--widths", default="1440")
    a = ap.parse_args()
    sys.exit(main(a.pages, a.long, [int(x) for x in a.widths.split(",")]))

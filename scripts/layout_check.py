"""Layout check: open a saved page at several window widths and list anything that spills
out of its box (placards, cards, toolbars, pop-ups, buttons). Run before shipping UI work:

    python scripts/layout_check.py page.html [--open ".bpc-edit,.price-edit"]

The page is a saved copy (e.g. from a test client) with /static/ pointed at the files.
Needs Playwright (pip install playwright; playwright install chromium). Exit code 1 if
anything spills."""
import argparse
import asyncio
import sys

CONTAINERS = (".dock-card", ".dock-head", ".proj-item", ".kpi", ".kpi-pl", ".card", ".sec-head", ".toolbar", ".top-acts", ".seg", ".price-pop",
              ".proj-panel", ".st-bub", ".fresh-bar", ".haul-src", ".shop-secs", ".stock-row", "button", ".btn",
              # ORE pages (Command Center)
              ".ore-kpi", ".ore-head", ".hv-pilot", ".hv-card", ".hv-quote", ".hv-steps li", ".hv-map-bar", ".hv-run-head",
              ".hv-book", ".hv-simform", ".hv-top", ".hv-facts", ".hv-cust", ".hv-row", ".hv-grid",
              # ORE pages (Planner)
              ".pl-tile", ".pl-st", ".pl-g", ".pl-lr", ".pl-th", ".pl-person", ".ore-form",
              ".pn-tile", ".pn-stock", ".pn-fold > summary", ".pn-sub-h", ".pn-pop-b", ".pn-menu", ".pn-col", ".pn-band",
              ".pn-strip", ".pl-gx")

JS = """(sel) => {
  const out = [];
  const seen = new Set();
  for (const c of document.querySelectorAll(sel)) {
    if (!c.offsetParent && getComputedStyle(c).position !== 'fixed') continue;   // hidden
    const r = c.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    for (const el of c.querySelectorAll('*')) {
      if (!el.offsetParent || el.closest('.tip-body, dialog, details:not([open]) > :not(summary)')) continue;
      const cs = getComputedStyle(el);
      if (cs.position === 'absolute' || cs.position === 'fixed' || cs.visibility === 'hidden') continue;
      const e = el.getBoundingClientRect();
      if (!e.width || !e.height) continue;
      const over = Math.max(e.right - r.right, r.left - e.left, e.bottom - r.bottom, r.top - e.top);
      let anc = el.parentElement, dup = false;
      while (anc && anc !== c) {                 // already reported, or inside a floating box
        const ap = getComputedStyle(anc).position;
        if (seen.has(anc) || ap === 'absolute' || ap === 'fixed') { dup = true; break; }
        anc = anc.parentElement;
      }
      if (over > 2 && !seen.has(el) && !dup) {
        seen.add(el);
        const name = (x) => x.tagName.toLowerCase() + (x.id ? '#' + x.id : '') +
          (x.className && typeof x.className === 'string' ? '.' + x.className.trim().split(/\\s+/).join('.') : '');
        out.push(`${name(el)} spills ${over.toFixed(0)}px out of ${name(c)}: "${(el.textContent || '').trim().slice(0, 40)}"`);
      }
    }
  }
  return out;
}"""


async def main(path: str, widths: list[int], opened: str, js: str = "") -> int:
    from playwright.async_api import async_playwright
    bad = 0
    async with async_playwright() as p:
        b = await p.chromium.launch()
        for w in widths:
            pg = await b.new_page(viewport={"width": w, "height": 1000})
            await pg.goto("file://" + path, wait_until="domcontentloaded")
            await pg.wait_for_timeout(300)
            await pg.evaluate("document.querySelectorAll('dialog[open]').forEach(d => d.close())")
            await pg.evaluate("document.querySelectorAll('details.mgroup').forEach(d => d.open = true)")
            for btn in ("all",):
                await pg.evaluate(f"document.querySelectorAll('[data-buyfilter=\"{btn}\"]').forEach(b => b.click())")
            if opened:
                await pg.evaluate(f"document.querySelectorAll({opened!r}).forEach(d => d.open = true)")
            if js:
                await pg.evaluate(js)
                await pg.wait_for_timeout(500)
            issues = await pg.evaluate(JS, ", ".join(CONTAINERS))
            for i in issues:
                print(f"[{w}px] {i}")
            bad += len(issues)
            await pg.close()
        await b.close()
    print(f"{bad} spill(s)" if bad else "Everything fits.")
    return 1 if bad else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("page")
    ap.add_argument("--widths", default="1280,1440,1920")
    ap.add_argument("--open", default="")
    ap.add_argument("--js", default="", help="script to run first, e.g. open a panel")
    a = ap.parse_args()
    sys.exit(asyncio.run(main(a.page, [int(x) for x in a.widths.split(",")], a.open, a.js)))

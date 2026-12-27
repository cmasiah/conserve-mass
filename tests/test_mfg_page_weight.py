"""Industry › Manufacturing: how heavy the page is for a big build, and how often it asks for things."""
import asyncio
import re
from pathlib import Path

from tests.mfg_big import HULLS, big_build
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)
from tests.test_manufacturing import _as_logged_in_pilot  # noqa: F401 (fixture)


def _walk(t, out):
    out.append(t)
    for k in t.get("kids") or []:
        _walk(k, out)
    return out


def test_drilldown_store_holds_each_set_of_parts_once(client, seeded, monkeypatch):  # noqa: F811
    """Three capital hulls: thousands of tiles in the tree, each distinct set of parts on the
    page once, inert until opened; and every branch still leads to exactly its own parts."""
    from app.services import mfg
    from app.web.routes.manufacturing import _finals, _tree
    big_build(client, seeded, monkeypatch)
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    tree = _tree(seeded, res, data)
    blocks: list = []
    finals = _finals(res, data, mfg.names(seeded, set(HULLS)), mfg.recipes(seeded), tree, mfg.settings(seeded), blocks)
    every = [t for f in finals for t in _walk(f, [])]
    assert len(every) > 5000 and len(blocks) < 150 and sum(len(b) for b in blocks) < 700
    for t in every:                                   # the block under a tile is exactly what that tile needs
        kids = t.get("kids") or []
        assert (t.get("block") is None) == (not kids)
        if kids:
            assert [(k["type_id"], k["qty"], k["raw"]) for k in blocks[t["block"]]] == [(k["type_id"], k["qty"], k["raw"]) for k in kids]
            assert len({k["type_id"] for k in kids}) == len(kids)                    # a path names one tile
            assert [k["raw"] for k in kids] == sorted(k["raw"] for k in kids)        # made parts first, then raw
    assert [f["key"] for f in finals] == [str(t) for t in HULLS]
    assert all(k["key"] == f"{f['key']}-{k['type_id']}" for f in finals for k in f["kids"])   # its own parts by their path
    # a part met again is worked out once
    same = [(c, d) for c in tree[0]["children"] for d in tree[1]["children"]
            if c["type_id"] == d["type_id"] and c["qty"] == d["qty"]]
    assert same and all(c is d for c, d in same)

    r = client.get("/industry/manufacturing")
    page = r.text
    assert page.count("<template data-sc-block=") == len(blocks) and page.count("<template data-sc-root=") == 3
    assert page.count('class="tr-node sc-node"') == sum(len(b) for b in blocks)
    store = page[page.index('id="sc-store"'):page.index("</section>", page.index('id="sc-store"'))]
    assert re.sub(r"<template[^>]*>.*?</template>", "", store, flags=re.S).count("<div") == 0   # nothing of it is live page
    assert '<template id="cost-card-src"><' in page.replace("\n", "") or re.search(r'<template id="cost-card-src">\s*<dialog id="cost-card"', page)
    assert len(page) < 2_500_000
    # where the time went, step by step
    steps = dict(re.findall(r"(\w+);dur=([\d.]+)", r.headers["server-timing"]))
    assert {"total", "db", "compute", "tree", "slots", "hubs", "tasks", "render"} <= set(steps) and all(float(v) >= 0 for v in steps.values())
    assert "render" in client.get("/industry/manufacturing?tab=settings").headers["server-timing"]


def test_a_lookup_under_way_is_not_started_again(client):  # noqa: F811
    from app.web.routes.manufacturing import _common as c

    async def main():
        loop, got = asyncio.get_running_loop(), []

        async def fetch(ids):
            got.append(set(ids))
            await asyncio.sleep(0.05)
        c._fetch_once(loop, "test", {1, 2}, fetch)
        await asyncio.sleep(0.01)
        assert c.fetching()
        c._fetch_once(loop, "test", {2, 3}, fetch)            # 2 is on its way already
        c._fetch_once(loop, "test", {1, 2}, fetch)            # all of it is
        c._fetch_once(loop, "test", set(), fetch)
        await asyncio.sleep(0.2)
        assert got == [{1, 2}, {3}] and not c.fetching()
        c._fetch_once(loop, "test", {1}, fetch)               # done with: asked again another time
        await asyncio.sleep(0.1)
        assert got[-1] == {1}

        async def fails(ids):
            raise RuntimeError("no network")
        c._fetch_once(loop, "test", {9}, fails)
        await asyncio.sleep(0.05)
        assert not c.fetching()                               # a failed lookup doesn't stay "under way"
    asyncio.run(main())
    assert client.get("/industry/manufacturing/pricing").json() == {"busy": False}


def test_the_page_redraws_when_prices_land_not_on_a_timer():
    js = Path("app/web/static/manufacturing.js").read_text()
    assert "'/industry/manufacturing/pricing'" in js and "setTimeout(go, 6000)" not in js
    assert "a.replaceChildren(...b.childNodes)" in js and "a.innerHTML = b.innerHTML" not in js
    assert "template[data-sc-block=" in js and "getElementById('cost-card-src')" in js

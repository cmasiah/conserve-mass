"""Industry › Build: how heavy the Plan step is for a big build, and how often prices are asked for."""
import asyncio
import json
import re

from tests.mfg_big import HULLS, big_build
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)
from tests.test_manufacturing import _as_logged_in_pilot  # noqa: F401 (fixture)


def test_a_big_builds_plan_step_stays_light_and_says_where_its_time_went(client, seeded, monkeypatch):  # noqa: F811
    """Thirteen capital hulls: the tree is one model on the page (a tile an item, however many
    products use it), and the Server-Timing header names each stage of the work."""
    big_build(client, seeded, monkeypatch)
    r = client.get("/industry/build/plan")
    page = r.text
    assert r.status_code == 200 and len(page) < 2_500_000
    model = json.loads(re.search(r'id="pn-model">(.*?)</script>', page, re.S).group(1))
    assert model["finals"] == [f"f{t}" for t in HULLS] and len(model["tiles"]) < 400
    steps = dict(re.findall(r"(\w+);dur=([\d.]+)", r.headers["server-timing"]))
    assert {"total", "db", "costing", "tree", "slots", "gate", "hubs", "model", "render"} <= set(steps) and all(float(v) >= 0 for v in steps.values())
    assert "render" in client.get("/industry/build/settings").headers["server-timing"]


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

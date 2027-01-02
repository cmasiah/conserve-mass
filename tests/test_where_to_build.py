"""Where to build: every figure is about the jobs still to install, and a click on "Use this"
changes the build's cost by exactly what its row said."""
import json
import re

import pytest
from sqlalchemy import update

from tests.test_manufacturing import HULL, PART, _as_logged_in_pilot, _jump_freighter, _naglfar_x2, client, seeded  # noqa: F401

A, R = 1_035_000_000_031, 1_035_000_000_032
HERE, THERE = 30000001, 30000002


@pytest.fixture
def world(client, seeded, monkeypatch):  # noqa: F811
    from app.models import AssetWatch, CostIndex, Location, MfgStructure, SdeType
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/structures/add", data={"csrf": csrf, "manual": "1", "system": "R3W-XU", "kind": "Sotiyo"})
    seeded.get(CostIndex, (THERE, "manufacturing")).cost_index = 0.01                # the other hub: cheaper jobs
    seeded.get(SdeType, PART).packaged_volume = 10_000
    _jump_freighter(seeded)
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == HERE, MfgStructure.pinned_manufacturing.is_(True)).values(structure_id=A))
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == THERE).values(structure_id=R))
    seeded.add_all([Location(location_id=A, kind="structure", name="Here - Sotiyo", system_name="AC2E-3", system_id=HERE),
                    Location(location_id=R, kind="structure", name="There - Sotiyo", system_name="R3W-XU", system_id=THERE),
                    AssetWatch(kind="site", target_id=A, label="Build"), AssetWatch(kind="site", target_id=R, label="Other")])
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "0"})

    def now():
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        res = mfg.compute(seeded, data)
        cmp = {c["type_id"]: c for c in mfg.hub_compare(seeded, res, data)}
        return res, cmp, mfg.hub_plans(seeded, res, data)
    return csrf, now


def _spent(res):
    """What is left to pay: materials at their price, job fees and jump fuel."""
    return res.job_cost + res.material_cost + res.haul_cost


def _there(row):
    return next(o for o in row["options"] if o["system_id"] == THERE)


def _stock(db, units, at=A):
    from app.models import Asset
    db.add(Asset(item_id=990_000 + at % 100, owner_type="character", owner_id=1, type_id=PART, quantity=units, location_id=at,
                 location_flag="Hangar", is_singleton=False, site_id=at))
    db.commit()


@pytest.mark.parametrize("done", [False, True])
def test_products_only_saves_what_its_row_says(client, seeded, world, done):  # noqa: F811
    """With the parts still to build, and with all of them already in the hangar."""
    csrf, now = world
    if done:
        _stock(seeded, 20)
    was, cmp, plans = now()
    assert cmp[PART]["done"] == done
    row = next(r for r in plans if r.get("split"))
    hull = _there(cmp[HULL])
    assert row["net"] == pytest.approx(hull["net"]) and row["trips"] == 1                      # one product: the same as its own menu says
    client.post("/industry/manufacturing/hubs", data={"csrf": csrf, "products_in": str(THERE)})
    then, _c, _p = now()
    assert _spent(then) - _spent(was) == pytest.approx(row["net"], abs=1)
    if done:                                                  # nothing is saved on parts that exist, and no row pretends to
        part = _there(cmp[PART])
        assert (part["delta"], part["haul"], part["net"]) == (0, 0, 0) and [bool(r.get("split")) for r in plans] == [False, True]


def test_products_only_leaves_the_parts_you_moved_where_they_are(client, seeded, world):  # noqa: F811
    from app.services import mfg
    csrf, now = world
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": PART, "system_id": str(THERE)})
    was, cmp, plans = now()
    row = next(r for r in plans if r.get("split"))
    assert row["delta"] == pytest.approx(_there(cmp[HULL])["delta"]) and row["net"] == pytest.approx(_there(cmp[HULL])["net"])
    client.post("/industry/manufacturing/hubs", data={"csrf": csrf, "products_in": str(THERE)})
    then, _c, plans = now()
    assert mfg.project_data(mfg.draft(seeded))["build_in"] == {str(PART): THERE, str(HULL): THERE}
    assert _spent(then) - _spent(was) == pytest.approx(row["net"], abs=1)
    # and back again: the products come home, the part stays
    back = next(r for r in plans if r.get("split") and r["system_id"] == HERE)
    client.post("/industry/manufacturing/hubs", data={"csrf": csrf, "products_in": str(HERE)})
    home, _c, _p = now()
    assert home.build_in == {PART: THERE} and _spent(home) - _spent(then) == pytest.approx(back["net"], abs=1)


def test_parts_that_lie_in_the_other_hub_are_not_hauled_there(client, seeded, world):  # noqa: F811
    _csrf, now = world
    _stock(seeded, 20, R)
    _was, cmp, plans = now()
    # the 20 parts are there already: building the hull there saves their trip home as well
    assert plans[0]["trips"] == 1 and _there(cmp[HULL])["haul"] < 0 and next(r for r in plans if r.get("split"))["trips"] == 0


def test_an_item_that_is_both_a_product_and_a_part_counts_both(client, seeded, world):  # noqa: F811
    csrf, now = world
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "3", "me": "0", "te": "0"})
    was, cmp, plans = now()
    steps = [st for st in was.plan.steps if st.type_id == PART]
    assert len(steps) == 2 and cmp[PART]["fee"] == pytest.approx(sum(st.fee.total for st in steps))
    assert [bool(r.get("split")) for r in plans] == [False, True]                            # both are products: one row says it all
    row = plans[1]
    client.post("/industry/manufacturing/hubs", data={"csrf": csrf, "products_in": str(THERE)})
    then, _c, _p = now()
    assert then.job_cost - was.job_cost == pytest.approx(row["delta"], abs=1)


def test_a_moved_part_that_is_built_says_so(client, seeded, world):  # noqa: F811
    csrf, _now = world
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": PART, "system_id": str(THERE)})
    _stock(seeded, 20)
    page = client.get("/industry/build/plan").text
    row = page.split('id="pl-w-moved"')[1].split("</tbody>")[0]
    assert "No jobs left" in row and "jobs still to install" in page
    assert json.loads(re.search(r'id="pn-model">(.*?)</script>', page, re.S).group(1))

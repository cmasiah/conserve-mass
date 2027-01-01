"""Industry › Planner: the new Build page beside Manufacturing (same build, same engine),
started builds that hold their parts back, and the reaction / window / finder planners."""
import json
import math
import re
from pathlib import Path

from sqlalchemy import select

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)
from tests.test_manufacturing import (GAS, GEL, HULL, PART, TRIT, _as_logged_in_pilot,  # noqa: F401
                                      _csrf, _naglfar_x2, _setup)

import pytest
from tests.conftest import step_for

APP = Path("app/web")


@pytest.fixture(autouse=True)
def _no_market_history(monkeypatch):
    """Never read Jita's trade history from ESI in tests."""
    from app.services import planner_jobs

    async def nothing(ids, budget=0):
        return 0
    monkeypatch.setattr(planner_jobs, "ensure_volumes", nothing)

PAGES = ["industry_build.html", "industry_settings.html", "industry_prices.html", "planner_reactions.html", "planner_window.html", "planner_finder.html"]


def _steps(client, *steps):
    """The Build page's steps as one text. Each shows its own part of the build, so a check
    on "the build page" reads them together."""
    return "\n".join(client.get(f"/industry/build/{s}").text for s in (steps or ("plan", "blueprints", "buy", "haul", "build", "sell")))


def _job(db, job_id, product, runs, minutes_ago=0, activity=1):
    from datetime import timedelta
    from app.db import utcnow
    from app.models import IndustryJob
    now = utcnow()
    db.add(IndustryJob(job_id=job_id, owner_type="character", owner_id=1, installer_id=1, activity_id=activity,
                       blueprint_type_id=9000, product_type_id=product, runs=runs, status="active",
                       start_date=now - timedelta(minutes=minutes_ago), end_date=now + timedelta(hours=5)))
    db.commit()


def test_the_build_page_shows_the_build_and_the_money_the_costing_gives(client, seeded, monkeypatch):
    from app.services import mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.3b"})
    seeded.expire_all()
    page = _steps(client)
    assert 'class="ore-hud pl plan bw"' in page and "planner-ore.css" in page and "/static/css/ore.css" in page
    for label in ("Profit", "Sells for", "Costs", "Still to buy"):
        assert f'k-l">{label}</span>' in page
    assert "Wave 1" in page and "Wave 3" in page
    # the same numbers the costing gives
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    lad = planner.ladder(res, data)
    assert lad["sale"] == res.sell_gross and abs(lad["profit"] - res.profit) < 1e-6
    assert abs(lad["cost"] - res.total_before) < 1e-6          # contract sale: no fees, no shipping


def test_one_tree_adds_shared_parts_and_splits_them_per_product(client, seeded, monkeypatch):
    from app.services import mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "5", "me": "10", "te": "20"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    tree = planner.merged_tree(res, data, mfg.recipes(seeded))
    assert [t["key"] for t in tree["levels"][0]] == [f"f{HULL}", f"f{PART}"]
    by = {t["key"]: t for lv in tree["levels"] for t in lv} | {t["key"]: t for t in tree["buys"]}
    # the plates are on the list (5 to sell) AND a part of the hulls (20): a product and a part
    assert by[f"f{PART}"]["qty"] == 5 and by[str(PART)]["qty"] == 20 and by[str(PART)]["kind"] == "made"
    assert by[str(PART)]["share"] == {HULL: 20} and by[str(PART)]["outs"] == [f"f{HULL}"]
    assert str(PART) not in [str(x) for x in by[f"f{PART}"]["outs"]]
    gel, trit = by[str(GEL)], by[str(TRIT)]
    assert gel["kind"] == "made" and trit["kind"] == "buy" and set(gel["share"]) == {HULL, PART}
    assert abs(sum(gel["share"].values()) - gel["qty"]) <= 1 and gel["share"][HULL] > gel["share"][PART]
    assert abs(sum(trit["share"].values()) - trit["qty"]) <= 1
    assert set(gel["outs"]) == {f"f{PART}", PART} and by[f"f{HULL}"]["ins"] == sorted([PART, TRIT])
    tiles = _model(_steps(client, "plan"))["tiles"]                       # one tile an item on the page, each with its share
    assert set(tiles[str(GEL)]["share"]) == {str(HULL), str(PART)} and f"f{PART}" in tiles and str(PART) in tiles


def test_reactions_are_added_in_runs(client, seeded, monkeypatch):
    from app.services import mfg
    _setup(seeded, monkeypatch)
    csrf = _csrf(client)
    info = client.get(f"/industry/planner/item?type_id={GEL}").json()
    assert info["activity"] == "reaction" and info["per_run"] == 200 and info["per_job"] == 250
    assert info["run_seconds"] == 10800 * 0.8          # Reactions V; no structure set up yet
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": GEL, "units": "250"})
    seeded.expire_all()
    rows = mfg.project_data(mfg.draft(seeded))["rows"]
    assert rows[0]["units"] == 50_000 and rows[0]["kind"] == "reaction"
    page = _steps(client)
    assert "runs · 50,000 u" in page
    client.post("/industry/planner/row/0", data={"csrf": csrf, "units": "500"})
    seeded.expire_all()
    assert mfg.project_data(mfg.draft(seeded))["rows"][0]["units"] == 100_000
    client.post("/industry/planner/row/0", data={"csrf": csrf, "delete": "1"})
    seeded.expire_all()
    assert mfg.project_data(mfg.draft(seeded))["rows"] == []


def test_a_started_build_holds_its_parts_until_its_jobs_are_installed(client, seeded, monkeypatch):
    from app.services import mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "First two", "clear": "1"})
    seeded.expire_all()
    b = planner.started(seeded)[0]
    assert b["name"] == "First two" and not b["done"] and mfg.project_data(mfg.draft(seeded))["rows"] == []
    held = planner.held_by(b)
    # nothing is installed: it holds what it buys, and no part it has yet to build
    assert held.get(TRIT, 0) > 0 and held.get(GAS, 0) > 0 and PART not in held and GEL not in held
    # the parts job goes in: the 20 plates in production are now held for the hulls
    _job(seeded, 501, PART, 20)
    assert planner.observe(seeded)
    seeded.commit()
    b = planner.started(seeded)[0]
    assert planner.held_by(b).get(PART) == 20 and planner.progress(b)["installed"] == 21      # (the plates are in: their gel is not waited for)
    # a second order straight after: the plates in production are not counted for it
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "me": "0", "te": "0"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert mfg.compute(seeded, dict(data)).plan.from_jobs.get(PART) == 10            # Manufacturing: as before
    data.update(planner.holds(seeded))
    assert data["_reserved_jobs"] == {501: 20} and PART not in data["_reserved"]     # its job is left out by id, not held as units
    assert not mfg.compute(seeded, data).plan.from_jobs.get(PART)                    # Planner: held back
    assert not mfg.compute(seeded, {**data, "use_jobs": False}).plan.from_jobs       # and the same with running jobs left out
    page = _steps(client)
    assert "First two" in page and "kept for started builds" in page
    assert "_reserved" not in mfg.project_data(mfg.draft(seeded))                    # never saved with the build
    # an old job from before the start never counts; the rest go in and the build is done
    _job(seeded, 400, HULL, 1, minutes_ago=600)
    _job(seeded, 502, GEL, 1, activity=11)
    _job(seeded, 503, HULL, 1)
    _job(seeded, 504, HULL, 1)
    planner.observe(seeded)
    seeded.commit()
    b = planner.started(seeded)[0]
    assert "400" not in b["seen"] and b["done"] and planner.held_by(b) == {}
    # every job is in: it holds no material any more, but the two hulls its jobs are making are
    # its own. A second order of the same hull does not count them as on their way...
    assert planner.made_by(b) == {HULL: 2} and planner.reserved(seeded) == {} and set(planner.jobs_held(seeded)) >= {503, 504}
    # (a build that needs that hull as a part would otherwise count the two as on their way)
    # ...until the build is finished: then nothing is held for it
    assert client.post(f"/industry/planner/started/{b['id']}/finish", data={"csrf": csrf}, follow_redirects=False).status_code == 303
    seeded.expire_all()
    assert planner.started(seeded) == [] and planner.reserved(seeded) == {}


def test_what_a_committed_build_holds_comes_off_the_hangar_before_running_jobs(client, seeded, monkeypatch):
    """A committed build's jobs are left out of other lists one by one (_reserved_jobs), so what
    it holds is parts it takes out of the hangar. Ten held: the next plan counts ten fewer in
    stock and all of a free job. Only what the hangar cannot cover comes off that job."""
    from app.services import mfg
    csrf, _home, _far = _two_stockpiles(client, seeded, monkeypatch)
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    stock0 = mfg.compute(seeded, dict(data)).plan.from_stock[PART]
    _job(seeded, 601, PART, 30)

    def costed(held):
        plan = mfg.compute(seeded, {**data, "_reserved": {PART: held}}).plan
        return plan.from_stock.get(PART, 0), plan.from_jobs.get(PART, 0)
    need = 20
    assert costed(0) == (stock0, need - stock0)
    assert costed(2) == (stock0 - 2, need - stock0 + 2)
    assert costed(stock0 + 15) == (0, 15)                                        # fifteen of the thirty are held too


def test_two_committed_builds_never_count_the_same_blueprint_copies(client, seeded, monkeypatch):
    """Two hulls committed, three more committed after, five one-run copies owned. The first
    build has its two; the second sees three free and is short of none; a third plan of one
    more hull is short of one. A copy in a running job covers nothing more."""
    from app.models import Blueprint, IndustryJob, SdeProduct
    from app.services import mfg, planner
    from sqlalchemy import select
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    bp = seeded.scalar(select(SdeProduct.blueprint_type_id).where(SdeProduct.type_id == HULL, SdeProduct.activity == "manufacturing"))
    for n in range(5):
        seeded.add(Blueprint(item_id=9100 + n, owner_type="character", owner_id=1, type_id=bp, location_id=1,
                             location_flag="Hangar", quantity=-2, material_efficiency=0, time_efficiency=0, runs=1))
    seeded.commit()

    def short(build=None):
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        data["_reserved_bp"] = planner.copies_held_for(seeded, data)
        return next(d for d in mfg.compute(seeded, data).coverage if HULL in d["products"])
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two"})
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "3", "me": "0", "te": "0"})
    assert (short()["short_runs"], short()["held_runs"]) == (0, 2)             # 5 owned − 2 held = 3 free
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Three"})
    seeded.expire_all()
    one, two = planner.started(seeded)
    assert planner.copies_held(seeded).get(HULL) == 5
    assert planner.copies_held(seeded, but=one["id"]).get(HULL) is None        # the older build is served first
    assert planner.copies_held(seeded, but=two["id"]).get(HULL) == 2
    assert short()["short_runs"] == 0                                           # on screen: "Three", still covered
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "me": "0", "te": "0"})
    row = short()
    assert (row["short_runs"], row["held_runs"], row["status"]) == (1, 5, "missing")
    page = client.get("/industry/build/blueprints").text.replace("&#34;", '"')
    assert '["Other builds hold", "5", "runs"]' in page
    # the first build installs a hull: its copy is in the job; four are left, three of them held
    seeded.add(IndustryJob(job_id=777, owner_type="character", owner_id=1, installer_id=1, activity_id=1, blueprint_id=9100,
                           blueprint_type_id=bp, product_type_id=HULL, runs=1, status="active",
                           start_date=planner.utcnow(), end_date=planner.utcnow()))
    seeded.commit()
    planner.observe(seeded)
    seeded.commit()
    row = short()
    assert (row["in_use"], row["held_runs"], row["short_runs"]) == (1, 4, 1)


def test_counting_running_jobs_never_moves_another_builds_numbers(client, seeded, monkeypatch):
    """Three committed builds of the same hull, each with its plates job in. A build counts
    its own job and no other build's; a new plan counts none of them, so what it has to buy,
    build and copy is the same with running jobs counted or left out."""
    from app.services import mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "One"})
    for name in ("Two", "Three"):
        client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
        client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "2", "me": "0", "te": "0"})
        client.post("/industry/planner/start", data={"csrf": csrf, "name": name})
    for n in (701, 702, 703):                                    # the oldest build with room takes each job
        _job(seeded, n, PART, 20)
    planner.observe(seeded)
    seeded.commit()
    seeded.expire_all()
    one, two, three = planner.started(seeded)
    assert [list(b["seen"]) for b in (one, two, three)] == [["701"], ["702"], ["703"]]
    assert planner.jobs_held(seeded, two["id"]) == {701: 20, 703: 20}

    def figures(use_jobs):
        seeded.expire_all()
        data = {**mfg.project_data(mfg.draft(seeded)), "use_jobs": use_jobs}
        data.update(planner.holds(seeded, data))
        res = mfg.compute(seeded, data)
        return (dict(res.plan.buy), {st.type_id: st.runs for st in res.plan.steps}, dict(res.plan.from_jobs),
                [(d["blueprint_type_id"], d["short_runs"]) for d in res.coverage])
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": two["id"]})
    assert figures(True)[2] == {PART: 20}                        # Two: its own twenty plates, not sixty
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "2", "me": "0", "te": "0"})
    on, off = figures(True), figures(False)
    assert on == off and not on[2] and on[1][PART] == 20         # a new plan: all twenty plates are still to build
    # a job no build has claimed (installed before any commit) still counts when jobs are counted
    _job(seeded, 600, PART, 5, minutes_ago=100000)
    assert figures(True)[2] == {PART: 5} and not figures(False)[2]


def test_a_job_bigger_than_one_build_needs_carries_on_to_the_next(client, seeded, monkeypatch):
    """Two committed builds needing twenty plates each, and one job of thirty: the older build
    counts twenty of its runs, the newer one the other ten. Its fee is shared the same way."""
    from app.services import planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "One"})
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "2", "me": "0", "te": "0"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two"})
    _job(seeded, 801, PART, 30)
    assert planner.observe(seeded)
    seeded.commit()
    seeded.expire_all()
    one, two = planner.started(seeded)
    assert one["seen"] == {"801": [PART, 20]} and two["seen"] == {"801": [PART, 10]}
    assert planner.jobs_held(seeded) == {801: 30} and planner.jobs_held(seeded, two["id"]) == {801: 20}
    assert not planner.observe(seeded)                           # nothing more to count


def test_a_wave_holds_only_what_waits_for_an_earlier_wave():
    """Wave 1 is everything that can start now. Fiber is made in this build, with some in
    stock: the stock goes to the items it covers in full, smallest first, so those start in
    wave 1 beside the reaction; an item it cannot cover waits for the fiber in wave 2, and the
    hull for its parts after that."""
    from types import SimpleNamespace as NS
    from app.services import build_parts
    FIBER, BATTERY, PLATES, BAY, HULL_ = 1, 2, 3, 4, 5

    def step(t, materials, activity="manufacturing"):
        return NS(type_id=t, materials=materials, runs=1, jobs=[1], seconds=60.0, row=None,
                  facility=NS(name="Here"), recipe=NS(activity=activity))
    steps = [step(FIBER, {34: 100}, "reaction"), step(BATTERY, {FIBER: 171, 34: 5}), step(PLATES, {FIBER: 513}),
             step(BAY, {FIBER: 939}), step(HULL_, {BATTERY: 2, PLATES: 6, BAY: 6})]
    names = {FIBER: "Reinforced Carbon Fiber", BATTERY: "Capital Capacitor Battery", PLATES: "Capital Armor Plates",
             BAY: "Capital Cargo Bay", HULL_: "Hull"}

    def waves(stock):
        res = NS(plan=NS(steps=steps, from_stock=stock, from_jobs={}), names=names)
        return [[it["name"] for it in w] for w in build_parts.build_order(res)]
    assert waves({}) == [["Reinforced Carbon Fiber"], ["Capital Armor Plates", "Capital Capacitor Battery", "Capital Cargo Bay"], ["Hull"]]
    # 700 fiber in stock: the batteries (171) and the plates (513) are covered, the bays (939) are not
    assert waves({FIBER: 700}) == [["Reinforced Carbon Fiber", "Capital Armor Plates", "Capital Capacitor Battery"], ["Capital Cargo Bay"], ["Hull"]]
    assert waves({FIBER: 200}) == [["Reinforced Carbon Fiber", "Capital Capacitor Battery"], ["Capital Armor Plates", "Capital Cargo Bay"], ["Hull"]]
    # stock of something that is not waited for changes nothing; an item that starts now no longer lists the fiber as needed
    res = NS(plan=NS(steps=steps, from_stock={FIBER: 200, 34: 9999}, from_jobs={}), names=names)
    first = {it["name"]: it["needs"] for it in build_parts.build_order(res)[0]}
    assert first == {"Reinforced Carbon Fiber": [], "Capital Capacitor Battery": []}


def test_a_job_goes_to_the_oldest_build_that_needs_it_how_many_included(client, seeded, monkeypatch):
    """An older build needs twenty plates for its hulls, with "How many" on the plates raised
    to forty (twenty spare); a newer build is committed to make forty plates itself. A job of
    forty plates is the older build's, in full: it asked for forty. The next job of forty is
    the newer build's. A job counted another way is put right the next time jobs are read."""
    from app.services import planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "make": "40"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Hulls"})
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "40", "me": "0", "te": "0"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Plates"})
    seeded.expire_all()
    hulls, plates = planner.started(seeded)
    assert hulls["steps"][str(PART)]["runs"] == 40 and plates["steps"][str(PART)]["runs"] == 40
    _job(seeded, 901, PART, 40)
    planner.observe(seeded)
    seeded.commit()
    seeded.expire_all()
    hulls, plates = planner.started(seeded)
    assert hulls["seen"] == {"901": [PART, 40]} and plates["seen"] == {}
    # counted for the newer build (as one release did): the next read deals it out again
    key = next(iter(planner._all(seeded)))
    planner.change_json(seeded, planner.STARTED_KEY, {}, lambda now: (now[key][0]["seen"].clear(),
                                                                      now[key][1]["seen"].update({"901": [PART, 40]}), now)[-1])
    seeded.commit()
    assert planner.observe(seeded)
    seeded.commit()
    seeded.expire_all()
    hulls, plates = planner.started(seeded)
    assert hulls["seen"] == {"901": [PART, 40]} and plates["seen"] == {}
    _job(seeded, 902, PART, 40)                                  # the next forty: the newer build's own
    planner.observe(seeded)
    seeded.commit()
    seeded.expire_all()
    assert planner.started(seeded)[1]["seen"] == {"902": [PART, 40]}


def test_how_many_raised_after_commit_still_claims_the_whole_job(client, seeded, monkeypatch):
    """A build committed needing twenty plates; "How many" is raised to forty afterwards and
    the list is not updated yet (it waits as the build's working copy). A job of forty is
    still that build's in full, not spilt to the next build."""
    from app.services import planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Hulls"})
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "make": "40"})      # after the commit
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})                     # its changes are set aside with it
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "40", "me": "0", "te": "0"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Plates"})
    seeded.expire_all()
    hulls, plates = planner.started(seeded)
    assert hulls["steps"][str(PART)]["runs"] == 20 and planner.list_of(hulls).get("make_total") == {str(PART): 40}
    _job(seeded, 901, PART, 40)
    planner.observe(seeded)
    seeded.commit()
    seeded.expire_all()
    hulls, plates = planner.started(seeded)
    assert hulls["seen"] == {"901": [PART, 40]} and plates["seen"] == {}


def test_a_committed_builds_own_product_job_is_not_asked_for_again(client, seeded, monkeypatch):
    """A build committed to make forty plates (the plates are on its build list). Once its job
    for all forty is in, the steps no longer ask to build them: the job shows as running, the
    wave is gone and nothing is bought for it. A job for part of them leaves the rest. Once
    delivered they are done, not asked for again. A plan that is no build counts none of it."""
    from app.models import IndustryJob
    from app.services import mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/row/0", data={"csrf": csrf, "delete": "1"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "40", "me": "0", "te": "0"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Plates"})

    def now():
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        data.update(planner.holds(seeded, data))
        return mfg.compute(seeded, data)
    res = now()
    assert next(st for st in res.plan.steps if st.type_id == PART).runs == 40 and not res.plan.row_started
    buy0 = dict(res.plan.buy)
    _job(seeded, 951, PART, 25)
    planner.observe(seeded)
    seeded.commit()
    res = now()
    assert res.plan.row_started == {PART: 25} and res.plan.from_jobs.get(PART) == 25
    assert next(st for st in res.plan.steps if st.type_id == PART).runs == 15          # the fifteen not yet in
    seeded.get(IndustryJob, 951).runs = 40
    seeded.commit()
    planner.observe(seeded)
    seeded.commit()
    res = now()
    assert res.plan.row_started == {PART: 40} and PART not in {st.type_id for st in res.plan.steps}
    assert all(res.plan.buy.get(t, 0) <= n for t, n in buy0.items()) and sum(res.plan.buy.values()) < sum(buy0.values())
    tile = next(t for t in _model(_steps(client, "plan"))["tiles"].values() if t["id"] == PART and t["kind"] == "final")
    assert (tile["short"], tile["coming"]) == (0, 40)
    assert "Capital Armor Plates" not in client.get("/industry/build/build").text.split('id="pl-waves"')[1].split("</section>")[0]
    # delivered and gone from the game's list: still the build's own, so still not asked for
    seeded.delete(seeded.get(IndustryJob, 951))
    seeded.commit()
    planner.observe(seeded)
    seeded.commit()
    res = now()
    assert res.plan.row_started == {PART: 40} and not res.plan.from_jobs.get(PART) and PART not in {st.type_id for st in res.plan.steps}
    # the same list as a plan (no build): nothing of that job is counted
    data = {k: v for k, v in mfg.project_data(mfg.draft(seeded)).items() if k != "build_id"}
    data.update(planner.holds(seeded, data))
    assert not mfg.compute(seeded, data).plan.row_started


def test_all_builds_adds_up_what_each_committed_build_shows(client, seeded, monkeypatch):
    """Two committed builds. "All builds" on the bar opens Blueprints, Buy and Haul for both,
    ADDED UP: each line is exactly the sum of what the two builds' own Buy steps list, an
    amount typed on one build included. Nothing can be changed from there."""
    from app.services import build_page, mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "First"})
    assert "/industry/build/all/buy" not in client.get("/industry/build/buy").text          # one build: nothing to add up
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "3", "me": "0", "te": "0"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Second"})
    client.post("/industry/manufacturing/buy-qty", data={"csrf": csrf, "type_id": str(TRIT), "qty": "7,777,777"})    # typed on the second build
    client.post("/industry/planner/update", data={"csrf": csrf})
    seeded.expire_all()
    first, second = planner.started(seeded)

    def copied(build):                         # what "Copy everything" on that build's own Buy step copies, as {name: units}
        client.post("/industry/planner/switch", data={"csrf": csrf, "to": build["id"]})
        seeded.expire_all()
        ctx = build_page.context(None, seeded, lean=True, fetch=False)
        return {ln.rpartition(" ")[0]: int(ln.rpartition(" ")[2]) for ln in ctx["shopping"].splitlines() if ln.strip()}
    one, two = copied(first), copied(second)
    assert two["Tritanium"] == 7_777_777 and one["Tritanium"] != two["Tritanium"]
    for on_screen in (second, first):          # whichever build is on screen, the sum is the same
        client.post("/industry/planner/switch", data={"csrf": csrf, "to": on_screen["id"]})
        seeded.expire_all()
        allb = build_page.all_builds(None, seeded, fetch=False)["all"]
        got = {r["name"]: (r["per"], r["total"]) for sec in allb["buy"]["sections"] for r in sec["rows"]}
        assert {n: t for n, (_p, t) in got.items()} == {n: one.get(n, 0) + two.get(n, 0) for n in set(one) | set(two)}
        assert got["Tritanium"][0] == [one["Tritanium"], 7_777_777]
        assert [b["name"] for b in allb["builds"]] == ["First", "Second"]
        text = {ln.rpartition(" ")[0]: int(ln.rpartition(" ")[2]) for ln in allb["buy"]["text"].splitlines() if ln.strip()}
        assert text == {n: t for n, (_p, t) in got.items()}                                # "Copy everything" copies the sums
    page = client.get("/industry/build/buy").text
    assert 'href="/industry/build/all/buy"' in page and ">All builds</b>" in page
    assert client.get("/industry/build/all", follow_redirects=False).headers["location"] == "/industry/build/all/buy"
    pages = {k: client.get(f"/industry/build/all/{k}").text for k in ("blueprints", "buy", "haul")}
    for k, text in pages.items():
        assert 'class="ore-sub bw-on is-all"' in text and 'class="bw-chip is-all is-here"' in text, k
        assert 'href="/industry/build/all/haul"' in text and "/industry/build/sell" not in text.split('class="bw-track"')[1].split("</nav>")[0], k
        assert 'class="bw-chip is-here"' not in text and "f.classList.add('is-off')" in text, k
    assert f"{one['Tritanium'] + 7_777_777:,}" in pages["buy"] and "7,777,777" in pages["buy"]
    assert client.get("/industry/build/all/plan").status_code == 404
    seeded.expire_all()
    assert planner.own(seeded, mfg.project_data(mfg.draft(seeded)))["name"] == "First"     # the steps still show one build


def test_planner_pages_follow_the_ore_text_and_hover_rules():
    for name in PAGES:
        f = APP / "templates" / name
        if not f.exists():
            continue
        src = f.read_text().replace("{% block title", "")
        for inc in re.findall(r'{% include "([^"]+)" %}', src):          # a page is its partials too
            src += (APP / "templates" / inc).read_text()
        assert 'class="ore-hud' in src and "/static/css/ore.css" in src and "hud.css" not in src, name
        assert " title=" not in src and "import tc" in src and "tc(" in src, name
        assert not re.search(r'<p[ >]|<ol>', src) and "tip-body" not in src, name
        for m in re.finditer(r"<table([^>]*)>", src):
            assert "sortable" in m.group(1) or "data-nosort" in m.group(1), name
    for sheet in ("planner-ore.css", "plan-ore.css", "build-ore.css"):
        css = re.sub(r"/\*.*?\*/", "", (APP / "static" / "css" / sheet).read_text(), flags=re.S)
        css = re.sub(r"@keyframes[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", css)
        css = re.sub(r"@media[^{]*\{", "", css)
        sels = [s.strip() for b in re.findall(r"([^{}]+)\{", css) for s in b.split(",") if s.strip()]
        assert sels and all(re.match(r"^\.ore-hud(\s|$|[.:\[])", s) for s in sels), sheet


def _ctx(seeded, ids):
    from app.services import planner_jobs as pj
    return pj.context(seeded, set(ids))


def test_a_reaction_job_is_costed_like_the_build_engine_and_valued_corp_first(client, seeded, monkeypatch):
    from app.services import mfg, planner_jobs as pj
    _naglfar_x2(client, seeded, monkeypatch)
    ctx = _ctx(seeded, {GEL, GAS})
    j = pj.value(ctx, pj.make_job(ctx, GEL, 250, "AC2E-3"))
    rec = mfg.recipes(seeded)[GEL]
    fac = mfg.facility(seeded, {h.name: h for h in mfg.hub_systems(seeded)}["AC2E-3"], "reaction", rec.family)
    cost = mfg.reaction_cost(rec, 50_000, 200, fac, ctx.price, ctx.adjusted, 250)
    assert j.units == 50_000 and j.takes == cost["materials"] and abs(j.cost() - cost["total"]) < 1e-6
    assert abs(j.days - 13.8) < 0.1                       # 250 runs of a 3h reaction in a T2-rigged Tatara
    assert j.where == "Corp JBV" and j.each == 1000.0 and j.profit() == 50_000 * 1000.0 - j.cost()
    assert abs(j.per_slot_day() - j.profit() / j.days) < 1e-6
    # an input with no price never reads as profit
    ctx.price[GAS] = 0
    assert pj.make_job(ctx, GEL, 250, "AC2E-3").unpriced == [GAS]
    assert pj.value(ctx, pj.make_job(ctx, GEL, 250, "AC2E-3")).profit() is None


def test_fill_respects_slots_budget_corp_cap_and_market_volume(client, seeded, monkeypatch):
    from app.services import planner_jobs as pj
    _naglfar_x2(client, seeded, monkeypatch)
    ctx = _ctx(seeded, {GEL, GAS})
    job = lambda: pj.value(ctx, pj.make_job(ctx, GEL, 250, "AC2E-3"))  # noqa: E731
    # volume unknown: one job, however many slots there are
    assert pj.fill(ctx, [job()], 10)["lines"][0]["n"] == 1
    # Jita trades 100k a day, 10% share, 13.8 days: 138k may be sold = 2 jobs of 50k
    ctx.vol[GEL] = 100_000.0
    plan = pj.fill(ctx, [job()], 10)
    assert plan["lines"][0]["n"] == 2 and plan["slots_used"] == 2 and plan["lines"][0]["corp"] == 100_000
    # corp takes 60k a cycle: the rest goes to Jita at its net price, and the limit grows by the cap
    ctx.ps["caps"][str(GEL)] = 60_000
    ln = pj.fill(ctx, [job()], 10)["lines"][0]
    assert ln["n"] == 3 and ln["corp"] == 60_000 and ln["jita"] == 90_000
    assert abs(ln["revenue"] - (60_000 * 1000.0 + 90_000 * ctx.jita_net(GEL))) < 1e-3
    # slots and budget stop it earlier
    assert pj.fill(ctx, [job()], 1)["lines"][0]["n"] == 1
    assert pj.fill(ctx, [job()], 10, budget=job().cost() * 2.5)["lines"][0]["n"] == 2
    # your own builds' jobs go in first and count no sale
    own = pj.fill(ctx, [job()], 2, first=[job()])
    assert own["lines"][0]["own"] and own["lines"][0]["profit"] == 0 and own["lines"][1]["n"] == 1
    assert "Atmospheric Gases" in own["shop_text"]


def test_reaction_window_and_finder_pages(client, seeded, monkeypatch):
    from app.services import planner_jobs as pj
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/planner/reactions").text
    assert 'class="ore-hud pl"' in page and "Main slots" in page and "Hand-over slots" in page
    assert "Titanium Carbide" in page and "own use" in page and "unrefined" in page and "Per slot-day" in page
    # settings: only what a form sends changes
    client.post("/industry/planner/settings", data={"csrf": csrf, "rx_slots": "20", "rx_budget": "1.5b", "back": "reactions"})
    seeded.expire_all()
    ps = pj.settings(seeded)
    assert ps["rx_slots"] == 20 and ps["rx_budget"] == 1.5e9 and ps["rx_runs"] == 250 and ps["rx_slots_other"] == 40
    client.post("/industry/planner/cap", data={"csrf": csrf, "type_id": GEL, "units": "80,000", "back": "reactions"})
    seeded.expire_all()
    assert pj.settings(seeded)["caps"] == {str(GEL): 80_000}
    client.post("/industry/planner/cap", data={"csrf": csrf, "type_id": GEL, "units": ""})
    seeded.expire_all()
    assert pj.settings(seeded)["caps"] == {}
    # window: a 30-day job of each item in the groups picked, in the window hub
    client.post("/industry/planner/settings", data={"csrf": csrf, "win_groups": ["", "Capital Construction Components"], "back": "window"})
    page = client.get("/industry/planner/window").text
    assert "L-A5XP" in page and "Capital Armor Plates" in page and "Submit list" in page and "no structure set" in page
    ctx = _ctx(seeded, {PART, TRIT, GEL})
    runs = pj.runs_in(ctx, ctx.rec[PART], "L-A5XP", 20, 30.0)
    j = pj.make_job(ctx, PART, runs, "L-A5XP", 10, 20)
    assert j.days <= 30.0 and pj.make_job(ctx, PART, runs + 1, "L-A5XP", 10, 20).days > 30.0
    # finder: one group at a time, with the gotchas flagged
    assert "Pick an item group" in client.get("/industry/planner/finder").text
    client.post("/industry/planner/settings", data={"csrf": csrf, "find_group": "Dreadnought", "back": "finder"})
    page = client.get("/industry/planner/finder").text
    assert "Naglfar" in page and "bulky" in page and "Shipping" in page
    # what to look at: a search (an item picks its group), category buttons, and groups as chips
    assert 'id="fd-q"' in page and 'placeholder="Search.."' in page and "<select" not in page.split('id="fd"')[1].split("</section>")[0]
    from app.services import planner_jobs as pj
    groups = pj.product_groups(seeded)
    assert ("Dreadnought", 1, "Ship") in groups and all(len(g) == 3 for g in groups)
    found = client.get("/industry/planner/finder/search", params={"q": "nagl"}).json()
    assert found["items"] == [{"name": "Naglfar", "group": "Dreadnought"}]          # type the ship, get its class
    assert client.get("/industry/planner/finder/search", params={"q": "dread"}).json()["groups"] == [{"name": "Dreadnought", "n": 1, "cat": "Ship"}]
    assert client.get("/industry/planner/finder/search", params={"q": "x"}).json() == {"groups": [], "items": []}
    # several groups at once, or a whole category
    parts = next(g for g, _n, c in groups if g != "Dreadnought")
    client.post("/industry/planner/settings", data={"csrf": csrf, "find_group": f"Dreadnought|{parts}", "back": "finder"})
    seeded.expire_all()
    assert pj.find_choice(pj.settings(seeded)["find_group"]) == ["Dreadnought", parts]
    both = client.get("/industry/planner/finder").text
    assert "Naglfar" in both and "Looking at" in both and f'data-drop="{parts}"' in both
    assert set(pj.group_products(seeded, ["cat:Ship"])) == set(pj.group_products(seeded, ["Dreadnought"]))
    client.post("/industry/planner/settings", data={"csrf": csrf, "find_group": "cat:Ship", "back": "finder"})
    ships = client.get("/industry/planner/finder").text
    assert "Naglfar" in ships and ">All Ship ✕</button>" in ships


def test_jita_volume_is_a_thirty_day_average():
    from app.services import planner_jobs as pj
    rows = [{"date": f"2026-11-{d:02d}", "volume": 300} for d in range(1, 11)]
    assert pj.daily_average(rows) == 100.0 and pj.daily_average([]) == 0.0


def test_one_strip_leads_round_the_workspace_and_the_old_pages_are_folded_into_build(client, seeded):
    """The side menu has Build (Planner and Manufacturing are folded into it, and still answer
    at their addresses; the Overview is part of Home); every page of the workspace carries
    the same strip, with its own entry filled."""
    r = client.get("/industry/overview", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/"
    for url, me in (("/industry/build/plan", "/industry/build"),
                    ("/industry/planner/reactions", "/industry/planner/reactions"), ("/industry/invention", "/industry/invention"),
                    ("/industry/planner/window", "/industry/planner/window"), ("/industry/planner/finder", "/industry/planner/finder"),
                    ("/industry/planner", "/industry/build"), ("/industry/planner/plan", "/industry/build")):
        page = client.get(url).text
        assert f'href="{me}" aria-pressed="true"' in page, url
        assert page.count('aria-label="Industry"') == 1 and page.count('class="ore-seg-b"') >= 5, url
        assert 'href="/industry/overview"' not in page, url
        assert 'data-tip="Build"' not in page and 'data-tip="Planner"' not in page and page.count('data-tip="Manufacturing"') == 1, url     # one entry, named Manufacturing on the menu only


def test_stock_to_keep_shows_what_is_short_and_feeds_the_plans(client, seeded, monkeypatch):
    from app.services import mfg, planner, planner_jobs as pj
    _setup(seeded, monkeypatch)
    csrf = _csrf(client)
    client.post("/industry/planner/targets", data={"csrf": csrf, "text": "Capital Armor Plates 30\nTitanium Carbide\t1,000\nNo Such Thing 5"})
    seeded.expire_all()
    assert pj.settings(seeded)["targets"] == {str(PART): 30, str(GEL): 1000}
    _job(seeded, 700, PART, 12)
    rows = {r["type_id"]: r for r in planner.targets_view(seeded, pj.settings(seeded)["targets"])}
    assert rows[PART]["coming"] == 12 and rows[PART]["short"] == 18 and not rows[PART]["reaction"]
    assert rows[GEL]["short"] == 1000 and rows[GEL]["reaction"] and rows[GEL]["runs"] == 5      # 200 a run
    page = _steps(client)
    assert "Stock to keep" in page and "2 short" in page and "Plan it" in page
    # the reaction planner makes the short reaction stock first
    assert "own use" in client.get("/industry/planner/reactions").text
    # keep 0 drops it
    client.post("/industry/planner/targets", data={"csrf": csrf, "type_id": GEL, "keep": "0"})
    seeded.expire_all()
    assert pj.settings(seeded)["targets"] == {str(PART): 30}
    assert mfg.project_data(mfg.draft(seeded))["rows"] == []


def test_fee_check_compares_the_predicted_job_fee_with_what_was_paid(client, seeded, monkeypatch):
    from app.models import IndustryJob, MfgStructure
    from app.services import mfg, mfg_calc as calc, planner
    _naglfar_x2(client, seeded, monkeypatch)
    site = seeded.scalars(select(MfgStructure).where(MfgStructure.pinned_manufacturing.is_(True))).one()
    assert planner.fee_check(seeded)["jobs"] == 0
    _job(seeded, 900, PART, 20)
    j = seeded.get(IndustryJob, 900)
    rec = mfg.recipes(seeded)[PART]
    hub = {h.name: h for h in mfg.hub_systems(seeded)}["AC2E-3"]
    want = calc.job_fee(calc.eiv(rec.materials, 20, mfg.adjusted_prices(seeded, set(rec.materials))),
                        mfg.facility(seeded, hub, "manufacturing", rec.family)).total
    j.cost, j.facility_id = want * 1.05, site.structure_id          # the game charged 5% more
    seeded.commit()
    out = planner.fee_check(seeded)
    assert out["jobs"] == 1 and abs(out["predicted"] - want) < 1e-6 and abs(out["off_pct"] + 4.76) < 0.01
    assert 'id="bw-feecheck-dlg"' in _steps(client, "sell")
    # an old job is left out: the index and CCP's prices have moved since
    _job(seeded, 901, PART, 20, minutes_ago=60 * 48)
    seeded.get(IndustryJob, 901).cost = 1.0
    seeded.get(IndustryJob, 901).facility_id = site.structure_id
    seeded.commit()
    assert planner.fee_check(seeded)["jobs"] == 1


def test_synced_jobs_keep_what_the_game_charged(seeded):
    from app.models import IndustryJob
    from app.services import industry
    industry._replace_jobs(seeded, "character", 1, [{
        "job_id": 77, "installer_id": 1, "activity_id": 1, "blueprint_type_id": 9002, "product_type_id": PART,
        "runs": 3, "status": "active", "cost": 1234.5, "start_date": "2026-12-19T00:00:00Z", "end_date": "2026-12-20T00:00:00Z"}])
    seeded.commit()
    assert seeded.get(IndustryJob, 77).cost == 1234.5


# ------------------------------------------------------------------ the Plan tab

def _model(page):
    return json.loads(re.search(r'id="pn-model">(.*?)</script>', page, re.S).group(1))


def test_the_plan_step_shows_the_verdict_and_one_tree_for_the_whole_build(client, seeded, monkeypatch):
    from app.services import mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "5", "me": "10", "te": "20"})
    # a hull sold on contract has no price until you set one: no profit, and the page names it
    page = _steps(client, "plan")
    assert "Naglfar has no sale price" in page and 'k-v dim">—' in page
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.3b"})
    page = _steps(client, "plan")
    assert "has no sale price" not in page
    assert 'class="ore-hud pl plan bw"' in page and "plan-ore.css" in page and "/static/plan.js" in page
    assert 'href="/industry/build" aria-pressed="true"' in page                 # Build is lit in the strip
    for label in ("Profit", "Sells for", "Costs", "Still to buy"):
        assert f'k-l">{label}</span>' in page
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    lad = planner.ladder(res, data)
    from app.web.templating import templates
    assert lad["profit"] is not None and templates.env.filters["isk"](lad["profit"]) in page
    m = _model(page)
    T = m["tiles"]
    # both products, each with what it takes itself: the hulls take 20 plates, the plates their own gel
    assert m["finals"] == [f"f{HULL}", f"f{PART}"]
    assert T[f"f{HULL}"]["takes"][str(PART)] == 20 and T[f"f{HULL}"]["chan"] == "contract"
    assert set(T[f"f{PART}"]["takes"]) == {str(TRIT), str(GEL)}
    # one tile per item for the whole build: the gel is rolled up over the hulls' plates and the plates sold
    gel = T[str(GEL)]
    assert gel["kind"] == "made" and set(gel["share"]) == {str(HULL), str(PART)}
    assert abs(sum(gel["share"].values()) - gel["qty"]) <= 1
    assert gel["takes"] and all(k in T for k in gel["ins"])
    assert T[str(PART)]["made"] and not T[str(TRIT)]["made"] and T[str(TRIT)]["source"] in ("buy", "depth", "depth+ship")
    assert [h["name"] for h in T[str(PART)]["hubs"]][0] == "AC2E-3" and T[str(PART)]["hubs"][0]["cur"]
    # the build list, with the sale channel and the copy cost on it
    assert 'action="/industry/planner/add"' in page and 'name="channel"' in page and "BPC a run" in page
    # the old pages' addresses land on the Build page
    for old, new in (("/industry/manufacturing", "/industry/build"), ("/industry/manufacturing?tab=settings", "/industry/build/settings"),
                     ("/industry/manufacturing?tab=prices", "/industry/build/prices"), ("/industry/planner", "/industry/build"),
                     ("/industry/planner/plan", "/industry/build/plan")):
        r = client.get(old, follow_redirects=False)
        assert r.status_code == 308 and r.headers["location"] == new, old


def test_the_plan_step_with_nothing_on_the_list_offers_the_add_box(client, seeded, monkeypatch):
    _setup(seeded, monkeypatch)
    page = _steps(client, "plan")
    assert "Plan a build" in page and 'id="pl-q"' in page and "pn-model" not in page


def test_a_price_choice_is_set_in_one_click(client, seeded, monkeypatch):
    """The Plan menu sets JBV / Depth / Depth + Shipping straight away (the tree button steps
    through them): a made item becomes a bought one, a raw one only changes its price."""
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    step = "/industry/manufacturing/step/%d"

    def now():
        seeded.expire_all()
        return mfg.project_data(mfg.draft(seeded)), mfg.settings(seeded).get("item_sources") or {}
    r = client.post(step % PART, data={"csrf": csrf, "source": "depth+ship"}, headers={"X-Requested-With": "fetch"})
    assert r.status_code == 200 and r.json() == {"ok": True}
    data, srcs = now()
    assert PART in data["buy"] and srcs[str(PART)] == "depth+ship"
    T = _model(_steps(client, "plan"))["tiles"]
    assert T[str(PART)]["kind"] == "buy" and T[str(PART)]["set_buy"] and T[str(PART)]["source"] == "depth+ship"
    client.post(step % TRIT, data={"csrf": csrf, "source": "depth"})
    data, srcs = now()
    assert TRIT not in data["buy"] and srcs[str(TRIT)] == "depth"
    client.post(step % TRIT, data={"csrf": csrf, "source": "anything else"})
    assert now()[1][str(TRIT)] == "depth"
    client.post(step % PART, data={"csrf": csrf, "buy": "0"})                 # Build it
    data, _ = now()
    assert PART not in data["buy"]
    assert _model(_steps(client, "plan"))["tiles"][str(PART)]["kind"] == "made"


def test_changes_made_on_a_step_come_back_to_it(client, seeded, monkeypatch):
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    plan = {"Referer": "http://testserver/industry/build/plan"}
    r = client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "5"}, headers=plan, follow_redirects=False)
    assert r.headers["location"] == "/industry/build/plan"
    r = client.post("/industry/planner/row/1", data={"csrf": csrf, "units": "7"}, headers=plan, follow_redirects=False)
    assert r.headers["location"] == "/industry/build/plan"
    r = client.post("/industry/planner/row/1", data={"csrf": csrf, "delete": "1"}, follow_redirects=False)
    assert r.headers["location"] == "/industry/build"                    # no page named: the Build page, on its last step


def test_wave_lengths_come_from_the_slot_plan_not_one_slot_an_item(client, seeded, monkeypatch):
    """Ten hull copies are ten jobs. Run one after another they take ten times one job; with
    slots to spread them over they take far less, and the wave says what the slot plan says."""
    from app.services import mfg, mfg_slots
    from app.services.build_parts import build_order as _build_order, job_spans as _job_spans, timed as _timed
    from app.web.routes.planner import _waves
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import _skills
    from app.models import Character
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/row/0", data={"csrf": csrf, "units": "10"})
    for cid in CHARS:                                     # two builders, five manufacturing slots each
        seeded.get(Character, cid).track_slots = True
        _skills(seeded, cid, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 4, "Reactions": 5,
                              "Capital Ship Construction": 3})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data, compare_split=False)
    slots = mfg_slots.plan_slots(seeded, res.plan, res.names, reserve=False)
    order = _build_order(res)
    hull = next(it for items in order for it in items if it["type_id"] == HULL)
    one_job = hull["seconds"] / 10
    spans = _job_spans(slots)
    assert spans[HULL]["jobs"] == 10                                    # every job found a slot
    waves = _waves(res, order, slots)
    top = next(w for w in waves if any(r["type_id"] == HULL for r in w["rows"]))
    row = next(r for r in top["rows"] if r["type_id"] == HULL)
    assert row["one_slot"] == pytest.approx(hull["seconds"])            # what the wave used to say
    assert row["seconds"] == pytest.approx(spans[HULL]["end"] - spans[HULL]["start"])
    assert one_job * 0.5 < row["seconds"] < hull["seconds"] * 0.75      # spread over slots, never under one job
    assert top["seconds"] == pytest.approx(row["seconds"])
    # the waves end when the slot plan ends
    assert max(s["end"] for s in spans.values()) == pytest.approx(slots.total_seconds)
    # an item the slot plan could not place keeps the one-slot time
    items, secs = _timed([hull], {})
    assert secs == hull["seconds"] and items[0]["seconds"] == hull["seconds"]


def _two_stockpiles(client, seeded, monkeypatch):
    """The Naglfar build with a home hangar in AC2E-3 and a Staging hangar in R3W-XU that
    holds plates and Tritanium."""
    from app.models import Asset, AssetWatch, Location
    from tests.test_manufacturing import _pin_sites
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    HOME, FAR = 1_035_000_000_001, 1_035_000_000_002
    for lid, name, sys_name in ((HOME, "AC2E-3 - Sotiyo", "AC2E-3"), (FAR, "R3W-XU - Keepstar", "R3W-XU")):
        seeded.add(Location(location_id=lid, kind="structure", name=name, system_name=sys_name))
    seeded.add_all([AssetWatch(kind="site", target_id=HOME, label="Build hangar"),
                    AssetWatch(kind="site", target_id=FAR, label="Staging")])
    for item, site, tid, qty in ((1, HOME, PART, 1), (2, FAR, PART, 10), (3, FAR, TRIT, 500)):
        seeded.add(Asset(item_id=item, owner_type="character", owner_id=1, type_id=tid, quantity=qty,
                         location_id=site, site_id=site))
    seeded.commit()
    _pin_sites(seeded, mfg_id=HOME)
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "1"})
    seeded.expire_all()
    return csrf, HOME, FAR


def test_a_haul_says_what_it_carries_and_can_be_bought_instead(client, seeded, monkeypatch):
    """Before wave 1: a haul opens into its items and what each is for. Stock you would
    rather leave where it is can be bought instead, per item, and hauled again later."""
    from app.services import mfg
    csrf, HOME, FAR = _two_stockpiles(client, seeded, monkeypatch)

    def now():
        seeded.expire_all()
        return mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    res = now()
    haul = next(h for h in res.hauls if h["site_id"] == FAR and h.get("stage") != "after")
    carried = {r["type_id"]: r["qty"] for r in haul["items"]}
    assert carried[PART] == 10 and carried[TRIT] == 500 and not res.no_haul
    buy0, plates0 = res.plan.buy.get(TRIT, 0), res.plan.from_stock[PART]
    page = _steps(client)
    row = page[page.index('<tr class="pl-hl"'):]
    assert f"<b>{haul['label']}</b>" in row and f"<b>{haul['to_label']}</b>" in row and "2 items" in row      # the line: place to place
    assert page.count('id="bw-haul-t"') == 1 and re.findall(r"<th[^>]*>([^<]*)</th>", page.split('id="bw-haul-t"')[1].split("</thead>")[0]) == ["By", "From", "To", "Carries", "Volume", "Jump fuel", ""]
    assert 'class="hv-pill pl-ship' in row and haul["ship"] in ("Blockade runner", "Jump freighter", "Freighter", "Deep space transport")   # the ship that flies it, first
    assert 'data-tip-rows=' in row and "Capital Armor Plates" in row and "for Naglfar" in row  # its hover: what, and what for
    assert 'action="/industry/manufacturing/haul/buy"' in row and "Buy instead" in row and "Buy all 2 instead" in row
    # leave the Tritanium in R3W: it is bought, the plates still come over
    r = client.post("/industry/manufacturing/haul/buy", data={"csrf": csrf, "type_id": str(TRIT), "site_id": str(FAR), "on": "1"},
                    headers={"X-Requested-With": "fetch"})
    assert r.json() == {"ok": True}
    res = now()
    haul = next(h for h in res.hauls if h["site_id"] == FAR and h.get("stage") != "after")
    assert {r["type_id"] for r in haul["items"]} == {PART}
    assert res.plan.buy[TRIT] == buy0 + 500 and res.plan.from_stock[PART] == plates0
    assert [(b["type_id"], b["site_id"], b["qty"], b["system"]) for b in res.no_haul] == [(TRIT, FAR, 500, "R3W-XU")]
    page = _steps(client)
    assert "Tritanium · 500 left in R3W-XU" in page and "Haul again" in page
    # the whole haul at once, then back again
    client.post("/industry/manufacturing/haul/buy", data={"csrf": csrf, "type_id": [str(TRIT), str(PART)], "site_id": str(FAR), "on": "1"})
    res = now()
    assert not [h for h in res.hauls if h["site_id"] == FAR and h.get("stage") != "after"] and res.plan.from_stock[PART] == 1
    client.post("/industry/manufacturing/haul/buy", data={"csrf": csrf, "type_id": [str(TRIT), str(PART)], "site_id": str(FAR), "on": "0"})
    res = now()
    assert not res.no_haul and res.plan.buy.get(TRIT, 0) == buy0 and res.plan.from_stock[PART] == plates0
    assert mfg.project_data(mfg.draft(seeded)).get("no_haul") == {}
    # a new build starts without it
    client.post("/industry/manufacturing/haul/buy", data={"csrf": csrf, "type_id": str(TRIT), "site_id": str(FAR), "on": "1"})
    client.post("/industry/manufacturing/clear", data={"csrf": csrf})
    seeded.expire_all()
    assert "no_haul" not in mfg.project_data(mfg.draft(seeded))


def test_hand_overs_name_who_gives_and_who_gets(client, seeded, monkeypatch):
    """They used to print the raw owner keys: ('corp', 98000001) → ('char', 90000001)."""
    move = {"site": 1, "site_label": "AC2E-3 - Sotiyo", "system": "AC2E-3", "kind": "before",
            "from": ("corp", 98000001), "to": ("char", 90000001), "from_label": "Test Corp", "to_label": "Test Pilot's hangar",
            "items": [{"type_id": TRIT, "name": "Tritanium", "qty": 7, "value": 31.5, "m3": 0.07, "for": ["Capital Armor Plates"]}],
            "value": 31.5, "m3": 0.07, "key": "hand:1"}
    from app.services import build_page
    monkeypatch.setattr(build_page.mfg_handover, "plan", lambda db, res, slots: {"moves": [move], "builders": {}})
    _naglfar_x2(client, seeded, monkeypatch)                  # (after the stand-in: adding to the list draws the page)
    page = _steps(client, "haul")
    assert re.search(r"<b>Test Corp</b></td>\s*<td[^>]*><i[^>]*>→</i><b>Test Pilot[^<]*</b>", page) and "(&#39;corp&#39;" not in page and "('corp'" not in page
    assert "Corp member contracts to Test Pilot." in page and "for Capital Armor Plates" in page


def test_plan_tiles_say_where_an_item_is_built_and_what_each_hub_costs(client, seeded, monkeypatch):
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    T = _model(_steps(client, "plan"))["tiles"]
    part = T[str(PART)]
    assert part["at"] == "" and not part["moved"]
    assert all(isinstance(h["idx"], float) for h in part["hubs"]) and part["hubs"][0]["idx"] > 0
    other = next(h for h in part["hubs"] if not h["home"])
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": str(PART), "system_id": str(other["id"])})
    part = _model(_steps(client, "plan"))["tiles"][str(PART)]
    assert part["at"] == other["name"] and part["moved"]
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": str(PART), "system_id": ""})
    assert _model(_steps(client, "plan"))["tiles"][str(PART)]["at"] == ""


def test_a_job_starts_when_its_own_inputs_are_ready_not_when_the_whole_level_is(client, seeded, monkeypatch):
    """A hull takes a plate (which waits for a long reaction) and a frame (which takes only
    minerals). The frame used to wait for the reaction too, because it sits on the plate's
    level. Now it starts at once, and only the plate waits."""
    from app.models import Character
    from app.services import mfg_calc as calc, mfg_slots
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import _skills
    _setup(seeded, monkeypatch)
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
        _skills(seeded, cid, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 4, "Reactions": 5})
    seeded.commit()
    H, PLATE, FRAME, GELX, ORE = 910_001, 910_002, 910_003, 910_004, 910_005
    DAY = 86_400
    rec = {H: calc.Recipe(920_001, "manufacturing", 1, {PLATE: 1, FRAME: 1}, time=2 * DAY, max_runs=1),
           PLATE: calc.Recipe(920_002, "manufacturing", 1, {GELX: 1}, time=1 * DAY, max_runs=10),
           FRAME: calc.Recipe(920_003, "manufacturing", 1, {ORE: 10}, time=3 * DAY, max_runs=10),
           GELX: calc.Recipe(920_004, "reaction", 1, {ORE: 5}, time=4 * DAY, max_runs=100)}
    plain = calc.Settings(0, 0, False, None)
    fac = calc.Facility(structure="NPC", me_rig="", te_rig="", rigged=False)
    plan = calc.plan([{"type_id": H, "units": 1, "me": 0, "te": 0, "bpo": False, "runs_per_job": 1}], rec, {},
                     lambda r: fac, {}, {}, default=plain, reaction_runs=100)
    depth = {st.type_id: st.depth for st in plan.steps}
    assert depth[PLATE] == depth[FRAME] == 1 and depth[GELX] == 2
    names = {H: "Hull", PLATE: "Plate", FRAME: "Frame", GELX: "Gel"}
    sp = mfg_slots.plan_slots(seeded, plan, names, reserve=False)
    assert not sp.unassigned
    at = {j["type_id"]: j for b in sp.builders for j in b.jobs}
    gel, plate, frame, hull = at[GELX], at[PLATE], at[FRAME], at[H]
    assert gel["start"] == 0 and frame["start"] == 0                      # the frame does not wait for the reaction
    assert plate["start"] == pytest.approx(gel["end"])                    # the plate does: it takes the gel
    assert hull["start"] == pytest.approx(max(plate["end"], frame["end"]))
    assert sp.total_seconds == pytest.approx(hull["end"])
    # level by level it was reaction, then the longer of plate and frame, then the hull
    by_level = gel["seconds"] + max(plate["seconds"], frame["seconds"]) + hull["seconds"]
    assert sp.total_seconds == pytest.approx(gel["seconds"] + plate["seconds"] + hull["seconds"]) and sp.total_seconds < by_level
    # the levels overlap now; each says its own span
    lv = {s["depth"]: s for s in sp.stages}
    assert lv[1]["start"] == 0 and lv[1]["end"] == pytest.approx(plate["end"]) and lv[2]["end"] == pytest.approx(gel["end"])
    # nothing runs in a slot that is still taken
    for b in sp.builders:
        for kind in ("manufacturing", "reaction"):
            js = sorted((j for j in b.jobs if (j["activity"] == "reaction") == (kind == "reaction")), key=lambda j: j["start"])
            cap = b.slots.get("reactions" if kind == "reaction" else "manufacturing", 0)
            for j in js:
                assert sum(1 for o in js if o["start"] < j["end"] and o["end"] > j["start"]) <= cap


def test_a_tile_is_only_short_when_something_is_left_to_do(client, seeded, monkeypatch):
    """The tree is drawn from one model: words, bar and hover card for every item, running
    jobs included. Need is for the whole build as
    if nothing were on hand; with parts already in stock, the minerals those parts would have
    taken are never needed, so the bar is full and the card says how much is already covered."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import Asset, AssetWatch, IndustryJob
    from app.services import mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    S = 1_035_000_000_001
    seeded.add(AssetWatch(kind="site", target_id=S, label="Hangar"))
    seeded.add_all([Asset(item_id=1, owner_type="character", owner_id=1, type_id=PART, quantity=12, location_id=S, site_id=S),
                    Asset(item_id=2, owner_type="character", owner_id=1, type_id=TRIT, quantity=2000, location_id=S, site_id=S)])
    now = utcnow()
    seeded.add(IndustryJob(job_id=9, owner_type="character", owner_id=1, installer_id=1, activity_id=1,
                           blueprint_type_id=PART + 1000, product_type_id=PART, runs=8, status="active",
                           start_date=now, end_date=now + timedelta(days=1)))
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "1"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    model = _model(_steps(client, "plan"))["tiles"]
    # The plates: 20 needed, 12 in stock, 8 in a running job, none left to make.
    part = next(t for t in model.values() if t["id"] == PART)
    assert (part["qty"], part["have"], part["used"], part["coming"], part["short"]) == (20, 12, 12, 8, 0)
    assert (part["state"], part["says"], part["bar"], part["covered"]) == ("jobs", "Building", [60.0, 40.0], 0)
    assert ["Building", "8", ""] in part["card"]
    # Tritanium: the whole build takes 2,752 (the hull's 1,898 and the plates' 854). The plates
    # are made or being made, so only the hull's 1,898 is used and 854 is never needed.
    trit = next(t for t in model.values() if t["id"] == TRIT)
    assert (trit["qty"], trit["have"], trit["used"], trit["short"], trit["coming"]) == (2752, 2000, 1898, 0, 0)
    assert res.plan.buy.get(TRIT, 0) == 0 and res.before.need[TRIT] == 2752
    assert (trit["covered"], trit["state"], trit["says"], trit["bar"]) == (854, "stock", "In stock", [100.0, 0.0])
    assert trit["card"][:3] == [["Need", "2,752", ""], ["Already covered", "854", ""],
                                ["In stock", "2,000", ""]]
    # Something really short says how much, and its bar stops there.
    seeded.get(Asset, 2).quantity = 1000
    seeded.commit()
    model = _model(_steps(client, "plan"))["tiles"]
    trit = next(t for t in model.values() if t["id"] == TRIT)
    assert (trit["short"], trit["state"], trit["says"], trit["says_part"]) == (898, "buy", "Buy 898", "To buy")
    assert trit["bar"] == [round((2752 - 898) * 100 / 2752, 2), 0.0] and trit["covered"] == 854
    assert planner.says(dict(model[str(TRIT)]))["card"] == trit["card"]            # one function decides it
    # On the face of a tile big numbers are shortened the same way everywhere; the card keeps them exact.
    assert [planner.amount(x) for x in (865, 99_999, 275_595, 34_757_799, 119_223_949, 2_100_000_000)] == \
        ["865", "99,999", "275.6K", "34.8M", "119.2M", "2.1B"]
    assert planner.says({"kind": "buy", "qty": 119_223_949, "have": 0, "short": 34_757_799, "price": 1.0})["says"] == "Buy 34.8M"
    # The bar: need 100, 50 in stock, 25 in jobs: green to 50, then the jobs' 25, and the jobs do
    # not finish it, so their part of the bar is not the "this completes it" blue.
    half = planner.says({"kind": "made", "qty": 100, "have": 50, "used": 50, "coming": 25, "short": 25, "price": 1.0})
    assert half["bar"] == [50.0, 25.0] and half["part"] is True and half["says"] == "Build 25"
    done = planner.says({"kind": "made", "qty": 100, "have": 50, "used": 50, "coming": 50, "short": 0, "price": 1.0})
    assert done["bar"] == [50.0, 50.0] and done["part"] is False and done["state"] == "jobs"
    assert planner.says({"kind": "made", "qty": 100, "have": 0, "short": 100, "price": 1.0})["part"] is False     # nothing running
    css = Path("app/web/static/css/planner-ore.css").read_text()
    assert ".m-jobs.is-part { background: var(--amber); }" in css and "transform-origin: left" in css
    # the bar is always there: it breathes, and a lighter fill runs along it now and then; nothing fades away
    assert "pn-breathe 5.5s" in css and "pn-fill 11s" in css and ".m-jobs::after" in css and "0% { transform: scaleX(0); opacity: 0; }" not in css
    assert "prefers-reduced-motion" in css.split("@keyframes pn-fill")[1]                       # still, for those who ask for it
    assert "${t.part ? ' is-part' : ''}" in Path("app/web/static/plan.js").read_text()
    assert "Building, still short" in client.get("/industry/build/plan").text
    assert trit["face"] == "2,752"
    assert "if (Math.abs(v) >= Math.max(d, 1e5)) return (v / d).toFixed(1) + u;" in Path("app/web/static/plan.js").read_text()
    js = Path("app/web/static/plan.js").read_text()
    assert "t.qty - t.short" not in js and "t.bar" in js and "t.card" in js        # the Plan tab draws the model, no sums of its own
    # Hover cards on the tree open upward, so the parts under a tile stay in view.
    plan_page = client.get("/industry/build/plan").text
    assert re.search(r'id="pn-tree" data-csrf="[^"]*" data-tip-side="top"', plan_page)
    tips = Path("app/web/static/tips.js").read_text()
    assert "side === 'top'" in tips and '[data-tip-side="top"]' in tips
    assert ".pn-sub .pn-row" not in Path("app/web/static/css/plan-ore.css").read_text()   # opened rows are centred like the rest


def test_a_started_build_keeps_what_it_really_cost_beside_its_plan(client, seeded, monkeypatch):
    """Jobs are kept after the game stops listing them, with the build they count towards, so
    a build has its actual job fees; market buys and sales in any wallet since it started are
    counted up to what it planned. Releasing it moves it to the past builds with all of that."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import IndustryJob, JobHistory, WalletTransaction
    from app.services import industry, mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two Naglfars"})
    seeded.expire_all()
    b = planner.started(seeded)[0]
    # The plan of the day is stored with the build.
    assert b["plan"]["fees"] == pytest.approx(res.job_cost) and b["plan"]["buy"] == pytest.approx(res.material_cost)
    assert b["plan"]["profit"] == pytest.approx(res.profit) and b["plan"]["sell_units"] == {str(HULL): 2}
    assert b["plan"]["buy_units"][str(TRIT)] == res.plan.buy[TRIT] == 2752
    # The jobs sync keeps every job it is shown.
    now = utcnow()
    def job(jid, product, runs, cost, ends):
        return {"job_id": jid, "installer_id": 1, "activity_id": 1, "blueprint_type_id": product + 1000,
                "product_type_id": product, "runs": runs, "cost": cost, "status": "active", "facility_id": 60,
                "start_date": (now + timedelta(minutes=1)).isoformat(), "end_date": ends.isoformat()}
    plates = job(501, PART, 30, 900_000.0, now - timedelta(seconds=1))        # 30 runs; the build only needs 20
    hull = job(502, HULL, 2, 4_000_000.0, now + timedelta(days=9))
    industry._replace_jobs(seeded, "character", 1, [plates])
    seeded.commit()
    assert {h.job_id: (h.status, h.closed_at, h.build_id) for h in seeded.scalars(select(JobHistory))} == {501: ("active", None, None)}
    # Counted towards the build: each job carries the build's id. (The plates are delivered
    # before the hulls go in.)
    assert planner.observe(seeded)
    seeded.commit()
    industry._replace_jobs(seeded, "character", 1, [dict(plates, status="delivered"), hull])
    seeded.commit()
    assert planner.observe(seeded)
    seeded.commit()
    assert {h.job_id: h.build_id for h in seeded.scalars(select(JobHistory))} == {501: b["id"], 502: b["id"]}
    # The game stops listing them: one had ended (delivered), one was pulled early (cancelled). Both stay.
    industry._replace_jobs(seeded, "character", 1, [])
    seeded.commit()
    assert not seeded.scalars(select(IndustryJob)).all()
    assert {h.job_id: h.status for h in seeded.scalars(select(JobHistory))} == {501: "delivered", 502: "cancelled"}
    assert all(h.closed_at is not None and h.cost for h in seeded.scalars(select(JobHistory)))
    # Wallets: 2,000 tritanium bought on a personal wallet and 1,500 on a corp wallet (the plan
    # was 2,752, so 752 of the second count); a buy from before the build started does not.
    seeded.add_all([
        WalletTransaction(transaction_id=1, owner_type="character", owner_id=1, division=0, type_id=TRIT, quantity=2000,
                          unit_price=5.0, is_buy=True, date=now + timedelta(hours=1)),
        WalletTransaction(transaction_id=2, owner_type="corporation", owner_id=9, division=1, type_id=TRIT, quantity=1500,
                          unit_price=6.0, is_buy=True, date=now + timedelta(hours=2)),
        WalletTransaction(transaction_id=3, owner_type="character", owner_id=1, division=0, type_id=TRIT, quantity=9999,
                          unit_price=1.0, is_buy=True, date=now - timedelta(days=2)),
        WalletTransaction(transaction_id=4, owner_type="character", owner_id=1, division=0, type_id=HULL, quantity=1,
                          unit_price=3.1e9, is_buy=False, date=now + timedelta(days=10))])
    seeded.commit()
    b = planner.started(seeded)[0]
    a = planner.actuals(seeded, [b])[b["id"]]
    assert a["jobs"] == 2 and a["fees"] == pytest.approx(900_000 * 20 / 30 + 4_000_000)     # only the build's share of the plates job
    assert (a["bought_units"], a["bought"]) == (2752, 2000 * 5.0 + 752 * 6.0)
    assert (a["sold_units"], a["sold"]) == (1, 3.1e9)
    page = _steps(client)
    assert "Job fees paid" in page and '["By contract", "' in page.replace("&#34;", '"') and "Past builds ·" not in page
    # Released: it is a past build, with the same figures.
    client.post(f"/industry/planner/started/{b['id']}/finish", data={"csrf": csrf})
    seeded.expire_all()
    assert not planner.started(seeded)
    old = planner.past(seeded)
    assert [x["id"] for x in old] == [b["id"]] and old[0]["closed"] and old[0]["plan"]["profit"] == pytest.approx(res.profit)
    assert planner.actuals(seeded, old)[b["id"]]["fees"] == pytest.approx(a["fees"])
    page = _steps(client)
    assert "Past builds · 1" in page and "Two Naglfars" in page and "Fees paid" in page
    # A build started before plans were kept still shows its fees.
    assert planner.actuals(seeded, [{**old[0], "plan": None}])[b["id"]]["bought"] == 0


def test_the_build_workspace_walks_one_build_through_its_steps(client, seeded, monkeypatch):
    """One page, six steps, the same build and figures as the Planner: each step shows its
    own part, the track says what is waiting and which step is next, Back and Next walk it in
    order, and a save made on a step comes back to that step."""
    from app.web.routes import workspace
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    first = client.get("/industry/build", follow_redirects=False)
    assert first.status_code == 307 and first.headers["location"] == "/industry/build/plan"
    assert client.get("/industry/build/nope").status_code == 404
    pages = {k: client.get(f"/industry/build/{k}").text for k in workspace.KEYS}
    assert workspace.KEYS == ["plan", "blueprints", "buy", "haul", "build", "sell"]
    for k, page in pages.items():
        assert page.count('<a class="bw-step') == 6 and 'aria-current="step"' in page, k      # the track, with where you are
        assert f'href="/industry/build/{k}" aria-current="step"' in page, k
        assert 'class="bw-todo"' in page and "pn-verdict" in page, k                         # what to do here, and the verdict on every step
    # Each step has its own part of the build, and only that.
    assert 'id="pn-tree"' in pages["plan"] and 'id="pn-model"' in pages["plan"] and "plan.js" in pages["plan"]
    assert 'id="pn-tree"' not in pages["buy"] and "plan.js" not in pages["buy"]
    assert 'id="bw-bps"' in pages["blueprints"] and "Runs short" in pages["blueprints"]
    assert 'id="bw-buy"' in pages["buy"] and "Copy everything" in pages["buy"] and "Copy list" in pages["buy"]
    assert 'id="bw-haul"' in pages["haul"]
    assert 'id="pl-waves"' in pages["build"] and 'action="/industry/planner/start"' in pages["build"]
    assert 'id="pl-money"' in pages["sell"] and 'id="bw-sell"' in pages["sell"]
    # Behind the money lines, each in a pop-up: every job's fee (they add up to the line), the stock used, the fee check.
    sell_page = pages["sell"]
    assert 'data-open-dialog="bw-fees-dlg"' in sell_page                # (the stock line only shows when stock is used)
    fees = sell_page.split('id="bw-fees-dlg"')[1].split("</dialog>")[0]
    from app.services import mfg as _mfg, planner as _planner
    _d = _mfg.project_data(_mfg.draft(seeded))
    res = _mfg.compute(seeded, dict(_d, _reserved=_planner.held_for(seeded, _d)), compare_split=False)
    assert "Gross cost" in fees and "Facility tax" in fees and "SCC" in fees and fees.count("<tr") == len([x for x in res.before.steps if x.fee]) + 1
    totals = [float(v) for v in re.findall(r'<td class="num" data-v="([\d.]+)"><b>', fees)]
    assert sum(totals) == pytest.approx(res.job_cost_before)
    stock = sell_page.split('id="bw-stock-dlg"')[1].split("</dialog>")[0]
    assert "Materials from stock" in stock and 'data-filter-v="raw" aria-pressed="true"' in stock and "Stock before" not in stock
    assert 'data-filter-v="reaction"' in fees and "data-filter-q" in fees
    # The tree is the Plan tab's own, from the same model.
    assert _model(pages["plan"]) == _model(_steps(client, "plan"))
    # The track: the first step with something waiting is marked as next; Back and Next walk in order.
    assert re.search(r'class="bw-step is-next[^"]*" href="/industry/build/blueprints"', pages["plan"])       # no blueprint is owned here
    assert "Next: Blueprints" in pages["plan"] and "Back:" not in pages["plan"]
    assert "Back: Buy" in pages["haul"] and "Next: Build" in pages["haul"]
    # Next goes to the next step with something to do: nothing to haul here, so Buy goes on to Build
    nav = pages["buy"].split('class="bw-nav"')[1].split("</div>")[0]
    assert "Next: Build" in nav and "Next: Haul" not in nav and "Passed over" in nav
    assert 'class="ore-preset bw-go bw-back"' in nav and 'class="ore-preset bw-go bw-next"' in nav        # one size, Next filled
    assert "Back: Build" in pages["sell"] and "Next:" not in pages["sell"]
    # A save made on a step comes back to that step (Planner and Manufacturing routes alike).
    came = {"referer": "http://testserver/industry/build/haul"}
    r = client.post("/industry/manufacturing/hubs", data={"csrf": csrf, "build_hub": "AC2E-3"}, headers=came, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/industry/build/haul"
    r = client.post("/industry/planner/start", data={"csrf": csrf, "name": "Pair"},
                    headers={"referer": "http://testserver/industry/build/build"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/industry/build/build"
    assert "Pair" in client.get("/industry/build/build").text                                  # the started build shows on Build
    r = client.post("/industry/planner/start", data={"csrf": csrf, "name": "Old way"}, follow_redirects=False)
    assert r.headers["location"] == "/industry/build"                                          # no page named: the Build page
    assert workspace.step_of("http://x/industry/build/sell?x=1") == "/industry/build/sell" and workspace.step_of("http://x/industry/build/zz") is None
    # An empty list: no steps, just the way to start one.
    for i in (1, 0):
        client.post(f"/industry/planner/row/{i}", data={"csrf": csrf, "delete": "1"})
    empty = client.get("/industry/build/buy").text
    assert "Plan a build" in empty and '<a class="bw-step' not in empty


def test_home_says_what_needs_you_now(client, seeded, monkeypatch):
    """Home's list across everything (what the Industry Overview held): jobs ready to deliver,
    the next step of the build on your list as a track, and started builds."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import IndustryJob
    from app.services import needs_you
    empty = client.get("/").text
    assert "Needs you" in empty and 'hv-pill-ok">Nothing' in empty and "Start a build" in empty and 'class="bw-track"' not in empty
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    now = utcnow()
    for jid, status, ends in ((701, "ready", now - timedelta(hours=1)), (702, "active", now - timedelta(minutes=1)),
                              (703, "active", now + timedelta(hours=5))):
        seeded.add(IndustryJob(job_id=jid, owner_type="character", owner_id=1, installer_id=1, activity_id=1,
                               blueprint_type_id=PART + 1000, product_type_id=PART, runs=1, status=status,
                               start_date=now - timedelta(days=1), end_date=ends))
    seeded.commit()
    assert needs_you.jobs(seeded) == {"ready": 2, "running": 1}       # ended counts as ready, whatever ESI still says
    page = client.get("/").text
    assert "2 jobs finished" in page and 'href="/industry/jobs">Jobs</a>' in page
    # The build on the list: every waiting step is a row, and the track marks the first one.
    needs = page.split('id="needs"')[1].split("</section>")[0]
    assert 'href="/industry/build/blueprints">Blueprints</a>' in needs and "short ·" in needs and ">Buy</a>" in needs
    assert 'class="bw-track"' in needs and 'class="bw-step is-next is-todo" href="/industry/build/blueprints"' in needs
    assert "started</a>" not in needs
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Pair"})
    needs = client.get("/").text.split('id="needs"')[1].split("</section>")[0]
    assert "Pair" in needs and "Still to install" in needs and "1 build started</a>" in needs


def test_homes_list_is_built_again_as_soon_as_something_is_saved(client, seeded, monkeypatch):
    """The list is kept for a moment so Home stays fast, but only while nothing was written:
    a change shows on the very next load."""
    from app.services import needs_you
    made = []
    real = needs_you.build
    monkeypatch.setattr(needs_you, "build", lambda *a, **k: made.append(1) or real(*a, **k))
    client.get("/")                                                   # the first visit sets the account up
    made.clear()
    client.get("/")
    client.get("/")
    assert len(made) == 1                                             # nothing written in between: shown as it was
    _naglfar_x2(client, seeded, monkeypatch)                   # a build goes on the list
    page = client.get("/").text
    assert len(made) == 2 and 'class="bw-track"' in page


def test_home_never_sets_off_a_price_or_order_fetch(client, seeded, monkeypatch):
    """Home reloads itself every two minutes. It shows the build from what is already kept and
    asks nothing of Jita or ESI; the Build page is where prices are brought up to date."""
    from app.services import build_page as routes
    _naglfar_x2(client, seeded, monkeypatch)
    asked = []
    monkeypatch.setattr(routes, "_refresh_prices", lambda *a, **k: asked.append("prices"))
    monkeypatch.setattr(routes, "_fetch_once", lambda *a, **k: asked.append("depth"))
    monkeypatch.setattr(routes, "fetch_home_orders", lambda *a, **k: asked.append("orders"))
    assert 'class="bw-track"' in client.get("/").text and asked == []
    client.get("/industry/build/buy")
    assert "prices" in asked and "orders" in asked


def test_a_part_can_be_made_in_a_bigger_number_than_the_build_needs(client, seeded, monkeypatch):
    """"How many" on a part: the build needs 20 plates; ask for 30 and the one job makes 30.
    The 10 spare are kept as stock (and valued as spare), their materials are bought, and the
    tree says so. A number at or under the need, or clearing it, goes back to what it needs."""
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)

    def now():
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        return mfg.compute(seeded, data), data
    base, _ = now()
    step0 = next(st for st in base.plan.steps if st.type_id == PART)
    assert base.plan.demand[PART] == 20 and not base.plan.more and step0.excess == 0
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "make": "30"})
    res, data = now()
    assert data["make_total"] == {str(PART): 30}
    st = next(x for x in res.plan.steps if x.type_id == PART)
    assert sum(1 for x in res.plan.steps if x.type_id == PART) == 1                 # one step, not two
    assert st.runs * st.recipe.units_per_run >= 30 and st.runs > step0.runs
    assert res.plan.demand[PART] == 30 and res.plan.more == {PART: 10} and st.excess >= 10
    assert res.plan.buy[TRIT] > base.plan.buy[TRIT] and res.material_cost > base.material_cost   # the spare's materials are bought
    assert res.spare_value >= st.excess * res.price[PART] > 0                        # and the spare counts as stock made
    # A job for all thirty is the making itself: nothing left to install (it used to count 20 and ask for 10 more).
    from app.models import IndustryJob
    _job(seeded, 4401, PART, 30)
    res30, _ = now()
    assert res30.plan.from_jobs.get(PART) == 30 and PART not in {x.type_id for x in res30.plan.steps}
    seeded.get(IndustryJob, 4401).runs = 24
    seeded.commit()
    res24, _ = now()
    assert res24.plan.from_jobs.get(PART) == 24 and next(x for x in res24.plan.steps if x.type_id == PART).runs == 6
    seeded.delete(seeded.get(IndustryJob, 4401))
    seeded.commit()
    page = _steps(client, "plan")
    tile = next(t for t in _model(page)["tiles"].values() if t["id"] == PART)
    assert (tile["qty"], tile["more"], tile["face"]) == (30, 10, "30")
    assert tile["card"][0] == ["Need", "30", ""]
    # The spare are made to be sold: to a corp mate at Jita buy unless you say otherwise, and the profit counts it.
    from app.models import MarketPrice
    from app.services import planner
    from app.utils import fmt_isk
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})    # a sale price: there is a profit
    res, data = now()
    jbv = float(seeded.get(MarketPrice, PART).jita_buy)
    assert res.spare_sold == [{"type_id": PART, "units": 10, "how": "jbv", "each": jbv, "isk": 10 * jbv}]
    assert res.profit == pytest.approx(res.sell_net + 10 * jbv - res.total_before)
    assert planner.ladder(res, data)["sale"] == pytest.approx(res.sell_gross + 10 * jbv)
    assert ["Spare", "10", ""] in tile["card"] and ["Sold at JBV", fmt_isk(10 * jbv), ""] in tile["card"] and tile["spare"] == "jbv"
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "spare": "keep"})
    kept, _ = now()
    assert kept.spare_sale == 0 and kept.profit == pytest.approx(res.profit - 10 * jbv)
    page = _steps(client, "plan")
    tile = next(t for t in _model(page)["tiles"].values() if t["id"] == PART)
    assert ["Spare", "10", ""] in tile["card"] and not [r for r in tile["card"] if r[0].startswith("Sold")] and tile["spare"] == "keep"
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "spare": "jsv"})
    sold, _ = now()
    jsv = float(seeded.get(MarketPrice, PART).jita_sell)
    assert sold.spare_sold[0]["how"] == "jsv" and sold.spare_sale == pytest.approx(10 * jsv) and jsv > jbv
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "spare": "fountain"})
    sold, _ = now()
    assert sold.spare_sold[0]["how"] == "fountain" and 0 < sold.spare_sale < 10 * jsv        # a tick under the cheapest sell, less fees
    js = Path("app/web/static/plan.js").read_text()
    assert "['jbv', 'JBV'], ['jsv', 'JSV'], ['fountain', 'Fountain']" in js and "pn-fly" in js and "Search the pilots" in js
    assert "keep: 'Not sold'" in Path("app/web/static/plan.js").read_text() and "fly(SPARE_NOW[how]" in Path("app/web/static/plan.js").read_text()      # the row says the choice itself
    js = Path("app/web/static/plan.js").read_text()
    assert "Quantity" in js and "Job Requirement: " in js and "pn-make-q" in js and "{ make: mk.value }" in js
    # Under what the build needs: nothing changes. Cleared: back to the need.
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "make": "15"})
    res, _ = now()
    assert not res.plan.more and res.plan.demand[PART] == 20 and res.material_cost == pytest.approx(base.material_cost)
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "make": ""})
    _, data = now()
    assert data["make_total"] == {}


def test_buy_lists_open_and_blueprints_show_what_is_short_and_can_ask_the_orchard(client, seeded, monkeypatch):
    """Feedback on the first Build page: a buy list opens to its items; the steps only say
    what applies; Blueprints shows what is short (in copies), folds the covered ones away and
    can ask the Orchard for the copies as your main."""
    from types import SimpleNamespace
    from app.models import Character, OrchardMember
    from app.services import mfg, orchard
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    buy = client.get("/industry/build/buy").text
    assert 'data-sort-key="build-buy-items"' in buy and '<span data-copy="Tritanium">Tritanium</span></td>' in buy          # the items, one click away
    assert "Open a list to see its items" in buy and "Keepstar" not in buy.split('class="bw-todo"')[1].split("</div>")[0]   # no Fountain list: no Fountain line
    bps = client.get("/industry/build/blueprints").text
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    miss = [d for d in res.coverage if d["short_runs"]]
    assert miss and f"{sum(d['short_jobs'] for d in miss)} cop" in bps and "Copies short" in bps
    assert 'action="/industry/build/orchard-request"' in bps and "Ask the Orchard" in bps
    have = [d for d in res.coverage if not d["short_runs"]]
    assert ('id="bw-bps-have"' in bps) == bool(have)

    # Asking opens a pop-up: the first time it lists this account's characters to choose from.
    for cid, name in ((2112000201, "Alt Hauler"), (2112000202, "Alt Miner")):
        seeded.add(Character(character_id=cid, name=name, corporation_id=98000001, account_id="test-account"))
    seeded.commit()
    mine = list(seeded.scalars(select(Character).where(Character.account_id == "test-account")))
    assert len(mine) >= 3
    bps = client.get("/industry/build/blueprints").text
    dlg = bps.split('<dialog id="orchard-ask"')[1].split("</dialog>")[0]
    assert 'data-open-dialog="orchard-ask"' in bps and "data-confirm" not in bps.split('id="bw-bps"')[1].split("</section>")[0]
    assert "Choose a character" in dlg and 'id="ask-pick" >' in dlg and "data-ask-change" not in dlg     # the list is open, nothing picked
    assert all(f'name="character_id" value="{c.character_id}"' in dlg for c in mine) and " checked" not in dlg
    assert 'name="contract_to" id="ask-to" value=""' in dlg and "/static/orchard-ask.js" in bps
    # The Orchard chip is a website: the cherry, an arrow, a new tab, and its address on hover.
    chip = bps.split('class="ore-chip ext-site"')[1].split("</a>")[0]
    assert 'class="ext-ico"' in chip and "ch-sway" in chip
    from app.config import get_settings
    cfg = get_settings()
    if cfg.orchard_ready:
        assert f'href="{cfg.orchard_root}"' in chip and 'target="_blank" rel="noopener"' in chip and "Orchard website" in chip and "↗" in chip
    else:
        assert 'href="/cherry"' in chip and "target=" not in chip

    asked = {}
    monkeypatch.setattr(orchard, "parse_bulk", lambda db, text: (asked.setdefault("text", text) and [
        {"id": 9001, "name": "Naglfar Blueprint", "asked": 2, "available": True, "runs": 2, "copies": 2},
        {"id": 9002, "name": "Gone Blueprint", "asked": 1, "available": False, "runs": 1, "copies": 1}], ["what is this 3"]))
    monkeypatch.setattr(orchard, "place_order", lambda db, member, wanted, note="", **k: asked.update(member=member.name, wanted=wanted, note=note, **k) or SimpleNamespace(id=7))

    async def corp_id_of(name):
        return 98555001 if name == "Alt Corp Holdings" else None
    monkeypatch.setattr(orchard, "contract_to_id", corp_id_of)
    # With several characters and none chosen yet, nothing is asked.
    r = client.post("/industry/build/orchard-request", data={"csrf": csrf, "lines": "Naglfar\t2\n"})
    assert "Pick the character to ask the Orchard as" in r.text and "wanted" not in asked
    # Somebody else's character cannot be asked as.
    client.post("/industry/build/orchard-request", data={"csrf": csrf, "lines": "Naglfar\t2\n", "character_id": "999"})
    assert "wanted" not in asked
    # Chosen: asked as that character, contracted to the alt corp typed, and both remembered.
    r = client.post("/industry/build/orchard-request", data={"csrf": csrf, "lines": "Naglfar\t2\n", "character_id": "2112000202",
                                                              "contract_to": "  Alt Corp   Holdings "}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/industry/build/blueprints"
    assert asked["text"] == "Naglfar\t2\n" and asked["wanted"] == [{"id": 9001, "runs": 2}] and asked["note"] == "From the Build page"
    assert asked["member"] == "Alt Miner" and (asked["contract_to"], asked["contract_to_id"]) == ("Alt Corp Holdings", 98555001)
    assert seeded.get(OrchardMember, 2112000202) is not None
    page = client.get("/industry/build/blueprints").text
    assert "Asked the Orchard for 2 copies of 1 blueprint as Alt Miner, contracted to Alt Corp Holdings" in page and "Gone Blueprint" in page
    # The next time the pop-up only confirms: that character, that corp, and a way to change.
    dlg = page.split('<dialog id="orchard-ask"')[1].split("</dialog>")[0]
    assert "<b>Alt Miner</b>" in dlg and 'id="ask-pick" hidden' in dlg and "data-ask-change" in dlg
    assert 'name="character_id" value="2112000202" data-name="Alt Miner" checked' in dlg and dlg.count(" checked") == 1
    assert 'name="contract_to" id="ask-to" value="Alt Corp Holdings"' in dlg
    # Confirming without touching anything asks the same way; typing the character's own name means itself.
    asked.clear()
    client.post("/industry/build/orchard-request", data={"csrf": csrf, "lines": "Naglfar\t2\n", "character_id": "2112000202",
                                                          "contract_to": "alt miner"})
    assert asked["member"] == "Alt Miner" and (asked["contract_to"], asked["contract_to_id"]) == ("", None)
    assert 'name="contract_to" id="ask-to" value=""' in client.get("/industry/build/blueprints").text
    # Changing the character is one pick, and that one is remembered instead.
    asked.clear()
    client.post("/industry/build/orchard-request", data={"csrf": csrf, "lines": "Naglfar\t2\n", "character_id": "2112000201"})
    assert asked["member"] == "Alt Hauler"
    assert "<b>Alt Hauler</b>" in client.get("/industry/build/blueprints").text.split('<dialog id="orchard-ask"')[1]
    # Nothing it can supply: it says so and places nothing (the choice is still remembered).
    asked.clear()
    monkeypatch.setattr(orchard, "parse_bulk", lambda db, text: ([], ["Naglfar 2"]))
    after = client.post("/industry/build/orchard-request", data={"csrf": csrf, "lines": "Naglfar\t2\n"}).text
    assert "wanted" not in asked and "Nothing to ask for" in after

    # Only members of the Orchard's own corporation can ask, as on its website: the others are
    # not offered and are refused; where the copies go is typed, so any corp can receive them.
    from app.models import Setting
    seeded.add(Character(character_id=2112000209, name="Other Corp Alt", corporation_id=98000777, account_id="test-account"))
    seeded.merge(Setting(key=orchard.CORP_KEY, value=json.dumps({"id": 98000001, "name": "Orchard Corp"})))
    seeded.commit()
    monkeypatch.setattr(orchard, "parse_bulk", lambda db, text: ([
        {"id": 9001, "name": "Naglfar Blueprint", "asked": 2, "available": True, "runs": 2, "copies": 2}], []))
    dlg = client.get("/industry/build/blueprints").text.split('<dialog id="orchard-ask"')[1].split("</dialog>")[0]
    assert 'value="2112000209"' not in dlg and 'value="2112000201"' in dlg and "Orchard Corp only" in dlg
    # The corp badge is not in the label any more (it ran into the next column): it sits beside
    # the choice and shows while that line is pointed at. Characters are portrait cards.
    label = dlg.split('<span class="k-l">Ask as</span>')[1]
    assert '<i class="hv-pill bw-ask-only">Orchard Corp only</i>' in label and dlg.count("Orchard Corp only") == 1
    assert 'portrait?size=128" width="64" height="64"' in dlg
    assert 'placeholder="Corporation or different character if desired"' in dlg
    css = Path("app/web/static/css/build-ore.css").read_text()
    assert ".bw-ask-c input { position: absolute; opacity: 0;" in css and ".bw-ask-c:has(input:checked)" in css       # no radio drawn; a click picks
    assert ".bw-ask-mid:hover .bw-ask-only" in css and ".bw-ask-row .ore-find::placeholder" in css
    asked.clear()
    r = client.post("/industry/build/orchard-request", data={"csrf": csrf, "lines": "Naglfar\t2\n", "character_id": "2112000209"})
    assert "wanted" not in asked and "Pick the character to ask the Orchard as" in r.text      # the outsider is refused
    client.post("/industry/build/orchard-request", data={"csrf": csrf, "lines": "Naglfar\t2\n", "character_id": "2112000201",
                                                          "contract_to": "Alt Corp Holdings"})
    assert asked["member"] == "Alt Hauler"                 # a member asks, and the copies go to the corp typed
    assert (asked["contract_to"], asked["contract_to_id"]) == ("Alt Corp Holdings", 98555001)
    # An account with nobody in that corporation is told so, and nothing is asked.
    seeded.merge(Setting(key=orchard.CORP_KEY, value=json.dumps({"id": 98000555, "name": "Elsewhere Inc"})))
    seeded.commit()
    asked.clear()
    page = client.post("/industry/build/orchard-request", data={"csrf": csrf, "lines": "Naglfar\t2\n", "character_id": "2112000201"}).text
    assert "wanted" not in asked and "None of your characters is in Elsewhere Inc" in page
    dlg = page.split('<dialog id="orchard-ask"')[1].split("</dialog>")[0]
    assert "No character of yours is in Elsewhere Inc" in dlg and 'name="character_id"' not in dlg and "Ask the Orchard</button>" not in dlg
    js = Path("app/web/static/plan.js").read_text()
    assert 'role="group" hidden' in js and "q.addEventListener('focus', show)" in js     # the pilot list opens only when asked for


def test_the_steps_carry_their_own_controls_and_the_phase_4_helpers(client, seeded, monkeypatch):
    """What the Build page gained after its first version: the finish time beside profit, an
    extra % you can set and an exact list on Buy, prices on Sell, what-ifs on request, a
    build-or-buy advisor, projects and a pasted fit, and restocking into the build."""
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})

    def now():
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        return mfg.compute(seeded, data), data
    res, data = now()
    # The verdict says when it finishes, on every step.
    assert "Finishes in" in Path("app/web/templates/partials/build/plan_verdict.html").read_text()   # shown once the slot plan has a length
    # Buy: the extra % is a click or any number; the exact list has no extra.
    buy = client.get("/industry/build/buy").text
    assert buy.count('name="buy_buffer_pct"') == 6 and "Copy exact" in buy and f"Tritanium {res.plan.buy[TRIT]}" in buy
    assert "Build needs" in buy and 'class="bw-bar"' in buy                                   # each line: need, stock and its bar
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "buy_buffer_pct": "5"}, headers={"X-Requested-With": "fetch"})
    assert re.search(r'aria-pressed="true">\+5%', client.get("/industry/build/buy").text)
    # Sell: the list's prices and channels are on the step; what-ifs only when asked for.
    sell = client.get("/industry/build/sell").text
    assert 'id="bw-prices"' in sell and 'action="/industry/planner/note"' in sell or 'name="value"' in sell
    assert "Work out job splitting" in sell and "Longest job" not in sell
    rows = mfg.what_ifs(seeded, data)
    assert [r["days"] for r in rows] == [0, 1, 2, 3] and rows[0]["extra"] == 0 and sum(r["now"] for r in rows) == 1
    assert rows[0]["profit"] == pytest.approx(res.profit) and all(r["jobs"] >= rows[0]["jobs"] for r in rows)
    assert all(r["longest"] <= rows[0]["longest"] + 1 for r in rows) and all(r["extra"] >= -1 for r in rows)
    asked = client.get("/industry/build/sell?whatif=1").text
    assert "Longest job" in asked and "Not split" in asked and asked.count("Use this</button>") == 3
    assert "One build or two" in asked and "One build or two" not in sell                    # the build twice over, also only on request
    # Plan: the advisor prices each part as if bought, and says when buying it is cheaper.
    seeded.merge(MarketPrice(type_id=PART, jita_buy=100.0, jita_sell=110.0, source="fuzzwork", updated_at=utcnow()))
    mfg.save_settings(seeded, {"item_sources": {str(PART): "buy"}})       # plates at Jita buy: no shipping on top
    seeded.commit()
    res, data = now()
    adv = {r["type_id"]: r for r in mfg.build_or_buy(seeded, res, data)}
    st = next(x for x in res.before.steps if x.type_id == PART)
    assert adv[PART]["units"] == 20 and adv[PART]["buy_each"] > 0
    gel = next(x for x in res.before.steps if x.type_id == GEL)        # the plates' gel is made here: it counts at what it costs to make
    made = sum(q * res.price[m] for m, q in gel.materials.items()) + gel.fee.total
    assert adv[PART]["build_each"] == pytest.approx((sum(q * res.price[m] for m, q in st.materials.items() if m != GEL) + made + st.fee.total) / 20)
    assert adv[PART]["saves"] == pytest.approx((adv[PART]["build_each"] - adv[PART]["buy_each"]) * 20) and adv[PART]["saves"] > 0
    plan = client.get("/industry/build/plan").text
    assert 'id="bw-advice"' in plan and "cheaper bought" in plan and f'action="/industry/manufacturing/step/{PART}"' in plan
    assert HULL not in adv                                                                    # what you put on the list is not judged
    # Build: who has slots, and leaving someone out of this build.
    from app.models import Character, CharacterSkill, EntityName
    seeded.merge(EntityName(entity_id=3380, name="Industry", category="inventory_type"))
    seeded.add(Character(character_id=9001, name="Slot Tester"))
    seeded.add(CharacterSkill(character_id=9001, skill_id=3380, trained_level=5, active_level=5))
    seeded.commit()
    # Characters: a card for each one with jobs in this build (a click opens their jobs); the
    # others are only in "Who builds", where anyone can be left out of this build or brought back.
    page = client.get("/industry/build/build").text
    cards, who = page.split('id="bw-people"')[1].split("</section>")[0], page.split('id="bw-who-dlg"')[1].split("</dialog>")[0]
    assert "Slot Tester" in who and 'data-open-dialog="bw-who-dlg"' in cards
    assert cards.count('class="bw-char"') == page.count('<dialog id="bw-jobs-') <= who.count('name="character_id"')
    assert '<i class="hv-pill hv-pill-ok">In</i>' in who and ">Leave out</button>" in who and ">Put back</button>" not in who and "1 left out" not in page
    assert "Who is on this build" in who and "Give a kind of work to one character" in who and "In → Left out" in who.replace("\\u2192", "→")
    for pe in re.findall(r'data-open-dialog="bw-jobs-(\d+)"', cards):                  # every card has its jobs pop-up
        assert f'<dialog id="bw-jobs-{pe}"' in page
    assert re.findall(r'data-open-dialog="bw-jobs-(\d+)"', cards)
    client.post("/industry/manufacturing/slots", data={"csrf": csrf, "character_id": "9001", "on": ""})
    page = client.get("/industry/build/build").text
    assert "1 left out" in page and '<i class="hv-pill hv-pill-cap">Left out</i>' in page and ">Put back</button>" in page
    client.post("/industry/manufacturing/slots", data={"csrf": csrf, "character_id": "9001", "on": "1"})
    assert "1 left out" not in client.get("/industry/build/build").text
    # Projects: save this build, see it on the overview, open it again.
    client.post("/industry/manufacturing/projects/save", data={"csrf": csrf, "name": "Two Naglfars"})
    over = client.get("/industry/build/plan").text
    assert "Two Naglfars" in over and 'class="bw-track"' in over and "/projects/" in over and "1 saved" in over
    # A pasted fit counts its hull, modules, rigs and drones; loaded charges and empty slots are left out.
    fit = "[Naglfar, Siege]\nCapital Armor Plates\nCapital Armor Plates\n[Empty Low slot]\n\nSiege Module II, Fusion XL\nHornet II x5\n"
    assert mfg.fit_as_lines(fit) == "Naglfar 1\nCapital Armor Plates 2\nSiege Module II 1\nHornet II 5"
    assert mfg.fit_as_lines("Naglfar 2\nTritanium 5") is None and mfg.fit_as_lines("") is None
    n0 = len(data["rows"])
    client.post("/industry/manufacturing/bulk-add", data={"csrf": csrf, "lines": fit})
    _, data = now()
    added = {r["type_id"]: r["units"] for r in data["rows"][n0:]}
    assert added == {HULL: 1, PART: 2}                                                        # what it can build; the rest is reported
    # Stock to keep: what is short and can be made goes onto the build list in one click.
    client.post("/industry/planner/targets", data={"csrf": csrf, "text": "Titanium Carbide\t1,000"})
    _, data = now()
    n1 = len(data["rows"])
    assert "Build what is short" in client.get("/industry/build/buy").text
    client.post("/industry/planner/targets/build", data={"csrf": csrf})
    _, data = now()
    assert len(data["rows"]) == n1 + 1 and data["rows"][-1]["type_id"] == GEL and data["rows"][-1]["units"] >= 1000
    client.post("/industry/planner/targets/build", data={"csrf": csrf})                       # already on the list: not added twice
    _, data = now()
    assert len(data["rows"]) == n1 + 1


def test_the_build_steps_carry_no_task_list_the_track_says_what_waits(client, seeded, monkeypatch):
    """The task list repeated the Buy and Haul steps' own lines, so it is gone: no drawer, no
    stored tasks, no routes. The track lights each step that has something waiting."""
    from sqlalchemy import inspect
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    pages = {k: client.get(f"/industry/build/{k}").text for k in ("plan", "blueprints", "buy", "haul", "build", "sell")}
    assert "mfg_tasks" not in inspect(seeded.get_bind()).get_table_names()
    assert client.post("/industry/manufacturing/tasks-clear", data={"csrf": csrf}).status_code in (404, 405)
    assert all('id="bw-tasks"' not in p for p in pages.values())
    assert re.search(r'class="bw-step[^"]* is-todo"[^>]*href="/industry/build/buy"', pages["plan"])


def test_the_steps_hold_the_choices_the_old_page_had(client, seeded, monkeypatch):
    """Gas raw or compressed and reactions normal or unrefined on Buy, the parts you often
    buy on Plan, a group of jobs given to one character on Build: each posts to the same
    action the Manufacturing page uses."""
    from app.db import utcnow
    from app.models import AdjustedPrice, Character, CharacterSkill, EntityName, MarketPrice
    from app.services import mfg
    from tests.test_manufacturing import CGAS, PYE
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    seeded.add(MarketPrice(type_id=CGAS, jita_buy=55.0, jita_sell=58.0, source="fuzzwork", updated_at=utcnow()))
    seeded.add(MarketPrice(type_id=PYE, jita_buy=1.0, jita_sell=1.1, source="fuzzwork", updated_at=utcnow()))
    seeded.add(AdjustedPrice(type_id=PYE, adjusted=1.0, average=1.0, updated_at=utcnow()))
    seeded.commit()
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "cs_gas": "buy"})
    mfg.clear_caches()

    def res():
        seeded.expire_all()
        return mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    buy = client.get("/industry/build/buy").text
    assert 'id="bw-gas"' in buy and "1 of 1 compressed" in buy and 'action="/industry/manufacturing/compressed"' in buy
    assert 'id="bw-alchemy"' in buy and 'action="/industry/manufacturing/alchemy"' in buy and "Refresh prices" in buy
    assert res().gas[0]["use"]
    client.post("/industry/manufacturing/alchemy", data={"csrf": csrf, "type_id": GEL, "on": "1"})
    assert res().alchemy[0]["use"] and "1 of 1 unrefined" in client.get("/industry/build/buy").text
    client.post("/industry/manufacturing/compressed", data={"csrf": csrf, "type_id": GAS, "on": "0"})
    client.post("/industry/manufacturing/alchemy", data={"csrf": csrf, "type_id": GEL, "on": "0"})
    buy = client.get("/industry/build/buy").text
    assert "0 of 1 compressed" in buy and "0 of 1 unrefined" in buy and not res().gas[0]["use"] and not res().alchemy[0]["use"]
    # Plan: parts switched to buy by hand can all be built again from Build or buy (its hover names them).
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "1"})
    plan = client.get("/industry/build/plan").text
    assert 'id="bw-often"' not in plan and "Build all · 1 bought" in plan and 'action="/industry/manufacturing/buy-bulk"' in plan
    assert re.search(r'Capital Armor Plates(&#34;|"), ?(&#34;|")Buy (→|\\u2192) Build', plan)          # the hover: what the click changes
    client.post("/industry/manufacturing/buy-bulk", data={"csrf": csrf, "clear": "1"})
    assert PART not in mfg.project_data(mfg.draft(seeded)).get("buy", []) or not res().plan.buy.get(PART)
    # Build: characters are tiles with a dot per slot; a group of jobs can go to one of them.
    seeded.merge(EntityName(entity_id=3380, name="Industry", category="inventory_type"))
    seeded.add(Character(character_id=9001, name="Slot Tester"))
    seeded.add(CharacterSkill(character_id=9001, skill_id=3380, trained_level=5, active_level=5))
    seeded.commit()
    page = client.get("/industry/build/build").text
    assert 'class="bw-chars"' in page and 'class="bw-dot is-' in page and "Slot Tester" in page
    if 'id="bw-who"' in page:
        assert 'action="/industry/manufacturing/assign-bulk"' in page and ">Automatic</button>" in page
    assert "Window build" in client.get("/industry/build/sell").text


def test_other_hubs_are_asked_only_on_a_click_and_only_advise(client, seeded, monkeypatch):
    """S5: the Buy step can say what is cheaper at Amarr, Dodixie, Rens or Hek. Nothing is
    fetched until the button is pressed; the answer is kept and the plan is left alone."""
    from app.services import mfg, prices
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    asked = []

    async def fake(type_ids, station=prices.JITA_STATION):
        asked.append((station, tuple(type_ids)))
        # Tritanium sells for a tenth at Amarr and dearer everywhere else; nothing else is listed.
        return {TRIT: (None, 0.5 if station == prices.OTHER_HUBS["Amarr"] else 99.0)} if TRIT in type_ids else {}
    monkeypatch.setattr(prices, "_fuzzwork", fake)
    monkeypatch.setattr(prices, "_HUB_SELL", {})
    page = client.get("/industry/build/buy").text
    assert 'id="bw-hubs"' in page and "Check Amarr, Dodixie, Rens, Hek" in page and not asked    # a page load asks nobody
    seeded.expire_all()
    before = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    r = client.post("/industry/build/hubs-check", data={"csrf": csrf})
    assert "/industry/build/buy" in str(r.url) and {s for s, _ in asked} == set(prices.OTHER_HUBS.values())
    page = r.text
    row = mfg.other_hubs(seeded, before)["rows"][0]
    assert row["type_id"] == TRIT and row["hub"] == "Amarr" and row["there"] == 0.5 and row["qty"] == before.plan.buy[TRIT]
    assert row["saves"] == pytest.approx((before.price[TRIT] - 0.5) * row["qty"]) and row["saves"] > 0
    assert "Check again" in page and ">Amarr</i>" in page and "Saves before hauling" in page
    n = len(asked)
    client.get("/industry/build/buy")                                                           # read from what is kept
    client.post("/industry/build/hubs-check", data={"csrf": csrf})                              # under an hour old: not asked again
    assert len(asked) == n
    seeded.expire_all()
    after = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert after.plan.buy == before.plan.buy and after.material_cost == pytest.approx(before.material_cost)


def test_isk_tied_up_runs_from_the_first_purchase_to_the_sale(client, seeded, monkeypatch):
    """S8: Sell says how much money the build holds and for how long: materials and stock at
    the start, each wave's job fees as it goes in, and what the profit is for each day held."""
    from app.services import mfg, planner
    from app.web.routes import planner as routes
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    from app.services import build_parts
    waves = routes._waves(res, build_parts.build_order(res), None)
    T = planner.tied_up(res, waves, res.profit)
    start = res.material_cost + res.stock_used + res.bpc_cost + res.haul_cost
    assert T["start"] == pytest.approx(start) and T["peak"] == pytest.approx(start + res.job_cost)
    assert [st["n"] for st in T["steps"]] == [w["n"] for w in waves] and T["steps"][0]["at"] == 0
    assert T["steps"][0]["total"] == pytest.approx(start + sum(r["fee"] for r in waves[0]["rows"]))
    assert T["steps"][-1]["total"] == pytest.approx(T["peak"]) and T["steps"][-1]["pct"] == 100
    assert T["seconds"] == sum(w["seconds"] for w in waves) and T["days"] == pytest.approx(T["seconds"] / 86400)
    assert T["per_day"] == pytest.approx(res.profit / T["days"])
    assert T["month_pct"] == pytest.approx(100 * res.profit / T["peak"] * 30 / T["days"])
    assert planner.tied_up(res, [], res.profit) is None and planner.tied_up(res, waves, None)["per_day"] is None
    page = client.get("/industry/build/sell").text
    assert 'id="bw-tied"' in page and "at the peak" in page and "a day</i>" in page and page.count('class="bw-tied"') == 1


def test_settings_and_prices_have_their_own_pages_in_the_new_look(client, seeded, monkeypatch):
    """Everything the Manufacturing page's Settings and Prices tabs held is on two pages of
    the Build workspace, posting to the same actions and coming back to where it was saved."""
    from sqlalchemy import select
    from app.models import MfgStructure
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/build/settings").text
    # Defaults: every field the save expects is in the one form (a partial post would reset the rest).
    for name in ("me", "te", "capital_me", "capital_te", "reaction_runs", "reaction_split_days", "mfg_split_days",
                 "slot_reserve_shown", "slot_reserve", "hubs", "build_hub", "reaction_hub"):
        assert f'name="{name}"' in page, name
    assert 'id="settings-form"' in page and page.count('form="settings-form" name="idx_') >= 2      # index overrides ride with it
    # Prices and fees: categories, rules, shipping, yields, the automatic choices, markets.
    for name in ("cs_minerals", "never_build", "fixed_buy", "imp_m3", "imp_coll", "imp_disc", "export_same", "exp_m3",
                 "decompress_yield", "alchemy_yield", "auto_compressed_gas", "auto_unrefined", "auto_fountain",
                 "buy_order_fee", "mk_name_0", "mk_broker_0", "mk_tax_0", "home_market"):
        assert f'name="{name}"' in page, name
    # Hubs: the structures added for the build, each with its own form, pins, rigs, tax and cover.
    sid = seeded.scalars(select(MfgStructure.structure_id)).first()
    assert f'action="/industry/manufacturing/structures/{sid}"' in page and 'name="pin"' in page and 'name="me_rig"' in page
    assert 'name="families"' in page and 'action="/industry/manufacturing/structures/add"' in page
    assert 'action="/industry/manufacturing/hubs/planning"' in page and 'action="/industry/manufacturing/hubs/supers"' in page
    assert page.count('action="/industry/manufacturing/refresh"') == 2
    # Saving from the page comes back to it, and the values hold.
    ref = {"referer": "http://testserver/industry/build/settings"}
    r = client.post("/industry/manufacturing/settings", headers=ref, data={
        "csrf": csrf, "me": "9", "te": "18", "capital_me": "8", "capital_te": "16", "reaction_runs": "500", "reaction_split_days": "",
        "mfg_split_days": "2", "slot_reserve_shown": "1", "hubs": "AC2E-3\nR3W-XU", "build_hub": "AC2E-3", "reaction_hub": "AC2E-3"})
    assert str(r.url).endswith("/industry/build/settings") and 'name="me" value="9"' in r.text and 'name="reaction_runs" value="500"' in r.text
    seeded.expire_all()
    s = mfg.settings(seeded)
    assert (s["me"], s["te"], s["capital_me"], s["reaction_runs"], s["mfg_split_days"]) == (9, 18, 8, 500, 2) and not s["slot_reserve"]
    r = client.post("/industry/manufacturing/settings/prices", headers=ref, data={"csrf": csrf, "auto_fountain": "0", "cs_minerals": "sell"})
    assert str(r.url).endswith("/industry/build/settings")
    seeded.expire_all()
    s = mfg.settings(seeded)
    assert s["auto_fountain"] is False and s["cat_sources"]["minerals"] == "sell" and s["me"] == 9      # a prices save leaves the defaults alone
    r = client.post(f"/industry/manufacturing/structures/{sid}", headers=ref, data={"csrf": csrf, "families_sent": "1", "me_rig": "t2", "te_rig": "t1", "research_rig": "none", "tax": "1.5", "families": "ships"})
    assert str(r.url).endswith("/industry/build/settings")
    seeded.expire_all()
    row = seeded.get(MfgStructure, sid)
    assert (row.me_rig, row.te_rig, row.tax) == ("t2", "t1", 1.5) and mfg.families(row) == {"ships"}
    # Prices: what the build is priced at, what its products count at, and prices typed by hand.
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.1b"})
    page = client.get("/industry/build/prices").text
    assert 'id="price-used"' in page and "Tritanium" in page and 'id="price-sell"' in page and 'id="price-hand"' in page
    assert "3.10B" in page and "3.00B" in page                                                # the newest counts; the earlier one is listed
    r = client.post("/industry/manufacturing/note/undo", headers={"referer": "http://testserver/industry/build/prices"},
                    data={"csrf": csrf, "kind": "sell", "type_id": HULL})
    assert str(r.url).endswith("/industry/build/prices") and "3.00B" in r.text and "3.10B" not in r.text
    # The Build page's own links lead here, not to the old page.
    head = client.get("/industry/build/plan").text
    assert 'href="/industry/build/settings"' in head and 'href="/industry/build/prices"' in head and "manufacturing?tab=" not in head


def test_buy_amounts_can_be_typed_blueprints_filtered_and_the_job_sheet_says_when(client, seeded, monkeypatch):
    """The last pieces of the Build page: an amount typed on Buy is kept with the build and
    is what the lists and the tasks say; Blueprints filter by kind; the job sheet numbers
    each person's jobs and says when each can start."""
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/build/buy").text
    worked = int(re.search(r"Tritanium (\d+)\n", page.replace("&#10;", "\n")).group(1)) if re.search(r"Tritanium (\d+)", page) else None
    assert 'action="/industry/manufacturing/buy-qty"' in page and f'name="type_id" value="{TRIT}"' in page
    client.post("/industry/manufacturing/buy-qty", data={"csrf": csrf, "type_id": TRIT, "qty": "5,000"})
    seeded.expire_all()
    assert mfg.project_data(mfg.draft(seeded))["buy_qty"] == {str(TRIT): 5000}
    page = client.get("/industry/build/buy").text
    assert 'name="qty" value="5,000"' in page and "Tritanium 5000" in page                    # the field, and the text that is copied
    assert "Tritanium 5000" in client.get("/industry/manufacturing").text                     # the old page's list agrees
    client.post("/industry/manufacturing/buy-qty", data={"csrf": csrf, "type_id": TRIT, "qty": ""})
    seeded.expire_all()
    assert mfg.project_data(mfg.draft(seeded))["buy_qty"] == {}
    page = client.get("/industry/build/buy").text
    assert "Tritanium 5000" not in page and (worked is None or f"Tritanium {worked}" in page)
    # Blueprints: a chip per kind there is, and each row says which it is.
    bps = client.get("/industry/build/blueprints").text
    assert 'data-tag="copy"' in bps and 'data-tag="reaction"' in bps and bps.count('data-tags="') >= 2
    # Job sheet: numbered steps with when each starts.
    build = client.get("/industry/build/build").text
    if 'id="pl-sheet"' in build:
        assert ">Step</th>" in build and ">Starts</th>" in build and (">Now</td>" in build or ">in " in build)


def test_reactions_lists_what_your_build_needs_first(client, seeded, monkeypatch):
    """The Reactions page says which of its jobs are for your own build: they take the first
    slots, and the panel leads back to the Build step."""
    _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/planner/reactions").text
    assert 'id="rx-needs"' in page and "Titanium Carbide" in page.split('id="rx-needs"')[1].split("</section>")[0]
    assert 'href="/industry/build/build"' in page and "First in line" in page


def test_the_projects_drawer_updates_and_deletes_and_never_loses_an_unsaved_list(client, seeded, monkeypatch):
    """The Projects drawer on the Plan step has three parts: the list as it stands, the saved
    projects (open, update with the list, delete) and the paste box. A project can be updated
    after the list changes; saving under a name already saved updates that project instead of
    making a second one; and opening a project or starting a new build keeps a list with
    changes no project holds as a project of its own first."""
    from app.models import MfgProject
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)

    def drawer():
        page = client.get("/industry/build/plan").text
        return page.split('id="bw-projects"')[1].split("</dialog>")[0]

    def saved():
        seeded.expire_all()
        return {p.name: mfg.project_data(p) for p in seeded.scalars(select(MfgProject).where(MfgProject.is_draft.is_(False)))}
    d = drawer()
    assert "On the list now" in d and "Saved projects" in d and "Add in bulk" in d
    assert "Not saved yet" in d and "2 × Naglfar" in d and "Nothing saved yet" in d and "list not saved" in d
    # Projects is a pop-up, opened from the build list's card (Plan step); it comes back open after a save
    plan = client.get("/industry/build/plan").text
    assert 'data-open-dialog="bw-projects-dlg"' in plan and 'class="pn-list-r"' in plan
    assert 'data-open-dialog="bw-projects-dlg"' not in client.get("/industry/build/buy").text
    assert "bw-pj-open" in Path("app/web/static/build-projects.js").read_text()
    client.post("/industry/manufacturing/projects/save", data={"csrf": csrf, "name": "Winter Order"})
    d = drawer()
    assert "Saved as Winter Order" in d and "List not saved" not in d and "List changed" not in d and "1 saved" in d
    assert "Update Winter Order</button>" not in d              # nothing to update yet
    pid = seeded.scalar(select(MfgProject.id).where(MfgProject.name == "Winter Order"))
    assert f"/projects/{pid}/delete" in d and 'data-confirm="Delete it?"' in d
    assert f"/projects/{pid}/load" not in d                     # it is what the list holds: nothing to open

    # The list changes: the drawer says so and offers to put the list into the project.
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "5", "me": "0", "te": "0"})
    d = drawer()
    assert "Changed since Winter Order · 1" in d and "1 changed since Winter Order" in d and "Update Winter Order</button>" in d
    # the pill and the Update button say what differs, as values: the plates went from none to five
    assert d.count('data-tip-head="Changed since Winter Order"') == 1 and 'data-tip-head="Update Winter Order"' in d
    assert re.search(r'Capital Armor Plates(&#34;|"), ?(&#34;|")0 (→|\\u2192) 5(&#34;|"), ?(&#34;|")\+5', d)
    assert "On the list · changed" in d and "Open again</button>" in d
    assert [r["type_id"] for r in saved()["Winter Order"]["rows"]] == [HULL]
    page = client.post("/industry/manufacturing/projects/save", data={"csrf": csrf, "project_id": str(pid)},
                       headers={"referer": "http://testserver/industry/build/plan"}).text
    assert "Updated “Winter Order” with the list." in page
    assert [r["type_id"] for r in saved()["Winter Order"]["rows"]] == [HULL, PART]
    assert "Saved as Winter Order" in drawer()

    # Saving under a name already saved updates that project: never two with one name.
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": GEL, "units": "100", "me": "0", "te": "0"})
    client.post("/industry/manufacturing/projects/save", data={"csrf": csrf, "name": "  winter order "})
    now = saved()
    assert list(now) == ["Winter Order"] and [r["type_id"] for r in now["Winter Order"]["rows"]] == [HULL, PART, GEL]
    assert 'data-pj-names=\'["Winter Order"]\'' in drawer() and "build-projects.js" in client.get("/industry/build/plan").text

    # A second project, then a change nobody saved: opening the first keeps the changed list.
    client.post("/industry/manufacturing/projects/save", data={"csrf": csrf, "name": "Spring Order"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "7", "me": "0", "te": "0"})
    d = drawer()
    assert "Changed since Spring Order" in d
    page = client.post(f"/industry/manufacturing/projects/{pid}/load", data={"csrf": csrf},
                       headers={"referer": "http://testserver/industry/build/plan"}).text
    assert "Opened “Winter Order”. The list you had is kept as “Spring Order (kept " in page
    now = saved()
    kept = next(n for n in now if n.startswith("Spring Order (kept "))
    assert len(now) == 3 and sum(r["units"] for r in now[kept]["rows"] if r["type_id"] == HULL) == 9
    assert sum(r["units"] for r in now["Spring Order"]["rows"] if r["type_id"] == HULL) == 2      # untouched
    # Opening one when nothing is unsaved keeps nothing extra.
    spring = seeded.scalar(select(MfgProject.id).where(MfgProject.name == "Spring Order"))
    page = client.post(f"/industry/manufacturing/projects/{spring}/load", data={"csrf": csrf},
                       headers={"referer": "http://testserver/industry/build/plan"}).text
    assert "Opened “Spring Order”." in page and "is kept as" not in page and len(saved()) == 3

    # A project that holds something else can take the list (two clicks; the two that already
    # hold it offer nothing to update), and old ones can be deleted from here.
    d = drawer()
    assert d.count('data-confirm="Replace it with the list?"') == 1 and d.count('data-confirm="Delete it?"') == 3
    kid = seeded.scalar(select(MfgProject.id).where(MfgProject.name == kept))
    client.post(f"/industry/manufacturing/projects/{kid}/delete", data={"csrf": csrf})
    assert sorted(saved()) == ["Spring Order", "Winter Order"] and kept not in drawer()

    # New build: a saved list is just emptied; a changed one is kept first. Both stay on Build.
    r = client.post("/industry/manufacturing/clear", data={"csrf": csrf}, follow_redirects=False,
                    headers={"referer": "http://testserver/industry/build/plan"})
    assert r.headers["location"] == "/industry/build/plan" and len(saved()) == 2
    page = client.get("/industry/build/plan").text
    d = page.split('id="bw-projects"')[1].split("</details>")[0]
    assert "Empty</i>" in d and "Save as new" not in d and d.count("Open</button>") == 2 and "Update</button>" not in d
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "me": "0", "te": "0"})
    page = client.post("/industry/manufacturing/clear", data={"csrf": csrf},
                       headers={"referer": "http://testserver/industry/build/plan"}).text
    assert "New build. The list you had is kept as “Unsaved list (kept " in page and len(saved()) == 3


def test_covered_blueprints_sit_under_a_green_bar_that_says_how_many(client, seeded, monkeypatch):
    """Covered blueprints fold under a centred green bar that reads "N Covered": chevrons
    either side, it remembers being open, and its table still sorts."""
    from app.models import Blueprint
    from app.services import mfg
    _naglfar_x2(client, seeded, monkeypatch)
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    part_bp = step_for(res.plan, PART).recipe.blueprint_type_id
    seeded.add(Blueprint(item_id=51, owner_type="corporation", owner_id=2, type_id=part_bp, location_id=1,
                         location_flag="CorpSAG1", quantity=-1, material_efficiency=10, time_efficiency=20, runs=-1))
    seeded.commit()
    page = client.get("/industry/build/blueprints").text
    fold = page.split('id="bw-bps-have"')[1].split("</details>")[0]
    assert 'class="bw-have"' in page and 'data-keep="bw-bps-have"' in page
    assert fold.count('class="bw-chev"') == 2 and "<b>1</b> Covered</span>" in fold       # just the count: the hull's copies are still short
    assert "you already have" not in fold
    assert 'class="ore-t sortable" data-sort-key="build-bps-have"' in fold and 'class="bw-have-drop"' in fold
    css = Path("app/web/static/css/build-ore.css").read_text()
    assert ".bw-have[open]::details-content" in css and "prefers-reduced-motion" in css.split(".bw-have[open]::details-content")[1]
    assert "details[data-keep]" in Path("app/web/static/ui.js").read_text()


def test_a_count_beside_a_copyable_name_copies_the_name_and_the_number(client, seeded, monkeypatch):
    """Names copy on a click; the counts beside them (runs, makes, units) now copy the name and
    the number together, as "Reinforced Carbon Fiber 290800": what you paste to a seller. The
    script marks whole counts only (never a price, a time or a percentage), and the Build
    page's tables carry copyable names so their counts get it too."""
    js = Path("app/web/static/ore-industry.js").read_text()
    assert "markCounts" in js and "td[data-copy-n]" in js and "dataset.copyN" in js
    assert "markCounts(live)" in js                                        # again after the page updates in place
    assert "td[data-copy-n]" in Path("app/web/static/css/ore-industry.css").read_text()
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    buy = client.get("/industry/build/buy").text
    row = buy.split('<span data-copy="Tritanium">Tritanium</span></td>')[1].split("</tr>")[0]
    assert re.search(r'<td class="num dim" data-v="\d+">[\d,]+</td>', row)                    # "Build needs": a plain count beside the name
    # Build or buy lists only what is cheaper bought: make the plates cheap, so there is a row to read
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import mfg
    seeded.merge(MarketPrice(type_id=PART, jita_buy=100.0, jita_sell=110.0, source="fuzzwork", updated_at=utcnow()))
    mfg.save_settings(seeded, {"item_sources": {str(PART): "buy"}})
    seeded.commit()
    plan = client.get("/industry/build/plan").text
    advice = plan.split('id="bw-advice"')[1].split("</section>")[0]
    assert '<span data-copy="Capital Armor Plates">Capital Armor Plates</span></td><td class="num" data-v="20">20</td>' in advice
    # cheaper to build: counted, not listed; the count's hover names it and what buying would add
    assert 'data-copy="Titanium Carbide"' not in advice and "1 cheaper built" in advice
    assert re.search(r'\["Titanium Carbide", "[^"]+", "dearer bought"\]', advice.replace("&#34;", '"'))
    # "Bought at" is a choice on the row: it prices the part another way without switching it to Buy
    assert '<option value="buy" selected>JBV</option>' in advice.replace("selected >", "selected>")
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "price_at": "depth"})
    seeded.expire_all()
    assert mfg.settings(seeded)["item_sources"][str(PART)] == "depth" and PART not in mfg.project_data(mfg.draft(seeded))["buy"]
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "price_at": "auto"})
    seeded.expire_all()
    assert str(PART) not in mfg.settings(seeded)["item_sources"]
    mfg.save_settings(seeded, {"item_sources": {str(PART): "buy"}})
    seeded.commit()
    seeded.merge(MarketPrice(type_id=PART, jita_buy=10_000_000.0, jita_sell=11_000_000.0, source="fuzzwork", updated_at=utcnow()))
    seeded.commit()
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two"})
    build = client.get("/industry/build/build").text
    assert re.search(r'<span data-copy="Capital Armor Plates"[^>]*>Capital Armor Plates</span></td>\s*<td[^>]*>.*?</td>\s*<td class="num" data-v="20">20</td>', build, re.S)


def test_homes_list_is_rebuilt_by_a_change_it_rests_on_and_not_by_a_write_elsewhere(client, seeded, monkeypatch):
    """Home keeps its "Needs you" list for a moment. It used to be rebuilt after any write
    anywhere; now it rests on the tables it was built from, so a sync mark or a token refresh
    leaves it standing while a job, a contract or a change to the build rebuilds it at once."""
    from app.db import utcnow
    from app.models import MarketPrice, SyncState
    from app.services import needs_you
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    built = []
    real = needs_you.build
    monkeypatch.setattr(needs_you, "build", lambda *a, **k: built.append(1) or real(*a, **k))
    assert client.get("/").status_code == 200 and len(built) == 1
    client.get("/")
    assert len(built) == 1                                        # kept
    seeded.add(SyncState(key="scratch:home", etag="x"))
    seeded.commit()
    client.get("/")
    assert len(built) == 1                                        # a write somewhere else: still kept
    seeded.merge(MarketPrice(type_id=TRIT, jita_buy=9.0, jita_sell=9.9, source="fuzzwork", updated_at=utcnow()))
    seeded.commit()
    client.get("/")
    assert len(built) == 2                                        # a price the build rests on
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": PART, "units": "3", "me": "0", "te": "0"})
    client.get("/")
    assert len(built) == 3                                        # the build itself
    kept = next(iter(needs_you._kept.values()))
    assert {"contracts", "industry_jobs", "settings", "mfg_projects"} <= kept[2] and "sync_state" not in kept[2]


def test_the_tile_menus_fly_out_does_not_share_a_class_with_the_trees_boxes():
    """The tree opens a part's requirements in a box of class pn-sub. The right-click menu's
    side menu once used the same class, and its "hidden until hovered" rule hid every box,
    so nothing in the tree would open."""
    import pathlib
    import re
    js = pathlib.Path("app/web/static/plan.js").read_text()
    css = pathlib.Path("app/web/static/css/plan-ore.css").read_text()
    assert "pn-flyout" in js and "box.className = 'pn-sub'" in js
    for rule in re.findall(r"([^{}]*\.pn-sub\b[^{}]*)\{([^}]*)\}", css):
        assert ".pn-fly" not in rule[0] and "display: none" not in rule[1].replace("display:none", "display: none"), rule[0]


def test_the_tree_starts_clean_on_a_view_swap_and_puts_panels_under_their_own_tile():
    """An open panel used to be placed while its column still spanned the page, so in
    Everything together it landed under the last tile of the column, far from its own; and
    what was opened in one view stayed open in the other. Panels now wait until the tree is
    laid out, a view swap closes them all, and a panel closes from its own header."""
    js = Path("app/web/static/plan.js").read_text()
    assert "waiting.push([host, el, f" in js and "function settle()" in js and "settle();" in js
    assert js.count("st.open.clear()") == 2                 # swapping views, and picking a product among the others
    assert "data-close" in js and "'--at'" in js            # Close on the panel; the notch under its tile
    css = Path("app/web/static/css/plan-ore.css").read_text()
    assert ".pn-sub-b::before" in css and ".pn-row:has(> .pn-tile.is-open)" in css
    # one at a time: the picked product is lit, the others lose the amber band and the back light
    assert ".pn-strip .pn-tile.is-picked" in css and "border-top: 2px solid var(--amber); background" not in css.split(".pn-tile.k-final {")[1].split("}")[0]


def test_waves_are_one_table_that_reads_as_what_to_install(client, seeded, monkeypatch):
    """Every wave shares one table, so the columns line up down the page: the item, how many
    jobs of how many runs, what comes out, where and how long. No fee column (fees are on Sell)."""
    _naglfar_x2(client, seeded, monkeypatch)
    waves = client.get("/industry/build/build").text.split('id="pl-waves"')[1].split("</section>")[0]
    assert waves.count("<table") == 1 and waves.count('<tbody class="pl-wave">') == waves.count('class="pl-wave-b"') >= 2
    assert re.findall(r"<th[^>]*>([^<]+)</th>", waves.split("</thead>")[0]) == ["Item", "Install", "Runs", "Makes", "Where", "Time"]
    assert '<span class="pl-job"><b>2</b> jobs × <b>1</b> run</span>' in waves                  # two hull copies: two jobs of one run
    assert '<i class="pl-kind ">Build</i>' in waves
    assert "Fee" not in waves


def _costed(seeded, b=None):
    """A list costed as its page costs it: a committed build's, or the plan on screen."""
    from app.services import mfg, planner
    data = ({"rows": [], "buy": [], "overrides": {}, **planner.list_of(b), "build_id": b["id"]} if b
            else mfg.project_data(mfg.draft(seeded)))
    data = {**data, **planner.holds(seeded, data if b else None)}
    return data, mfg.compute(seeded, data)


def test_what_an_older_build_makes_on_top_of_its_need_feeds_the_later_builds(client, seeded, monkeypatch):
    """The first build needs twenty plates and is told to make forty ("How many"). The twenty
    spare are on their way for the next builds, oldest first: the second (ten) neither makes
    its own nor buys for them, and a third list gets the ten that are left."""
    from app.services import planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "make": "40"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "First"})
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "me": "0", "te": "0"})
    seeded.expire_all()
    data, res = _costed(seeded)
    assert data["_spare"] == {PART: 20} and PART not in data["_reserved"]
    assert res.plan.from_jobs.get(PART) == 10 and PART not in {st.type_id for st in res.plan.steps}
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Second"})
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "2", "me": "0", "te": "0"})
    seeded.expire_all()
    first, second = planner.started(seeded)
    data, res = _costed(seeded)
    assert data["_spare"] == {PART: 20} and data["_reserved"].get(PART) == 10        # the second build's ten come off the spare
    assert res.plan.from_jobs.get(PART) == 10                                         # ten left for a list of twenty
    assert sum(st.runs for st in res.plan.steps if st.type_id == PART) == 10
    # The second build as its own page costs it: the same ten, from the first build.
    data, res = _costed(seeded, second)
    assert res.plan.from_jobs.get(PART) == 10 and PART not in {st.type_id for st in res.plan.steps}
    # The job of forty goes in: all of it is the first build's, and the spare is still on its way.
    _job(seeded, 801, PART, 40)
    planner.observe(seeded)
    seeded.commit()
    first, second = planner.started(seeded)
    assert first["seen"] == {"801": [PART, 40]} and not second["seen"]
    data, res = _costed(seeded, second)
    assert data["_reserved_jobs"] == {801: 40} and data["_spare"] == {PART: 20} and res.plan.from_jobs.get(PART) == 10


def test_parts_already_in_the_hangar_are_the_oldest_builds_and_its_jobs_are_not_waited_for(client, seeded, monkeypatch):
    """The first build's twenty plates reach the hangar without a job of its own (bought, or
    built before it was committed). They are held for it; a plates job started afterwards is
    the second build's, which shows it as building and not the first build's plates as its stock."""
    from app.models import Asset, AssetWatch
    from app.services import planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "First"})
    client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "me": "0", "te": "0"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Second"})
    S = 1_035_000_000_001
    seeded.add(AssetWatch(kind="site", target_id=S, label="Hangar"))
    seeded.add(Asset(item_id=1, owner_type="character", owner_id=1, type_id=PART, quantity=20, location_id=S, site_id=S))
    seeded.commit()
    _job(seeded, 811, PART, 10)
    planner.observe(seeded)
    seeded.commit()
    first, second = planner.started(seeded)
    assert not first["seen"] and second["seen"] == {"811": [PART, 10]}
    assert str(PART) not in first["left"] and str(HULL) in first["left"] and not first["done"]
    data, res = _costed(seeded, second)
    assert data["_reserved"].get(PART) == 20
    assert not res.plan.from_stock.get(PART) and res.plan.from_jobs.get(PART) == 10
    # The first build itself: its plates are in stock, nothing to build for them.
    data, res = _costed(seeded, first)
    assert res.plan.from_stock.get(PART) == 20 and PART not in {st.type_id for st in res.plan.steps}


SAVES = 0.99 * 0.958          # what the test Sotiyo leaves of a job's materials
# A real evening: twelve parts, what lay in the hangar, what the first and the second build
# take of each, and the runs in the slots (a job is bigger than what either build is short of).
_PARTS_EVENING = [(81, 67, 28, 40), (96, 79, 28, 40), (124, 104, 42, 40), (83, 64, 21, 40), (91, 52, 21, 0), (57, 52, 21, 40),
                  (73, 45, 28, 0), (96, 70, 77, 80), (86, 52, 21, 0), (78, 57, 28, 40), (118, 89, 42, 40), (154, 131, 0, 0)]


@pytest.mark.parametrize("job_age", [0, 600])                  # started after the second build was committed, and long before
def test_the_hangar_goes_to_the_older_build_and_the_running_jobs_to_the_later_one(client, seeded, monkeypatch, job_age):
    """The first build takes its parts out of the hangar, not out of jobs that end tomorrow. So
    the second build has only what is left there; the rest of its need is in the running jobs
    and says Building. It said In stock: the first build's hold came off the jobs first."""
    from app.db import utcnow
    from app.models import AdjustedPrice, Asset, AssetWatch, SdeActivity, SdeBlueprint, SdeMaterial, SdeProduct, SdeType
    from app.services import mfg, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    S, one, two, first_part = 1_035_000_000_001, 81001, 81002, 82001
    parts = [first_part + n for n in range(len(_PARTS_EVENING))]
    # (the test Sotiyo takes a few per cent off: asked for so much more that the need is the evening's own)
    asks = lambda n: next(q for q in range(n, n + 30) if math.ceil(round(q * SAVES, 6)) == n)      # noqa: E731
    takes = {**{p: {TRIT: 5} for p in parts}, one: {p: asks(r[1]) for p, r in zip(parts, _PARTS_EVENING)},
             two: {p: asks(r[2]) for p, r in zip(parts, _PARTS_EVENING) if r[2]}}
    for t, mats in takes.items():
        seeded.add(SdeType(type_id=t, name=f"Thing {t}", group_id=485 if t in (one, two) else 873, category_id=6 if t in (one, two) else 4,
                           volume=1.0, packaged_volume=1.0, portion_size=1, published=True))
        seeded.add(AdjustedPrice(type_id=t, adjusted=100.0, average=100.0, updated_at=utcnow()))
        seeded.add(SdeType(type_id=t + 100_000, name=f"Thing {t} Blueprint", group_id=105, category_id=9, volume=0.01, portion_size=1, published=True))
        seeded.add(SdeBlueprint(blueprint_type_id=t + 100_000, max_runs=1 if t in (one, two) else 400))
        seeded.add(SdeActivity(blueprint_type_id=t + 100_000, activity="manufacturing", time=3600))
        seeded.add(SdeProduct(blueprint_type_id=t + 100_000, activity="manufacturing", type_id=t, quantity=1))
        seeded.add_all([SdeMaterial(blueprint_type_id=t + 100_000, activity="manufacturing", type_id=m, quantity=q) for m, q in mats.items()])
    seeded.add(AssetWatch(kind="site", target_id=S, label="Hangar"))
    seeded.commit()
    mfg.clear_caches()
    client.post("/industry/planner/row/0", data={"csrf": csrf, "delete": "1"})
    for t, name in ((one, "First"), (two, "Second")):
        client.post("/industry/planner/add", data={"csrf": csrf, "type_id": t, "units": "1", "me": "0", "te": "0"})
        client.post("/industry/planner/start", data={"csrf": csrf, "name": name})
        if t == one:
            client.post("/industry/planner/switch", data={"csrf": csrf, "to": "plan"})
    # the parts are in the hangar and the jobs in the slots
    for n, (p, (stock, _a, _b, runs)) in enumerate(zip(parts, _PARTS_EVENING)):
        seeded.add(Asset(item_id=n + 1, owner_type="character", owner_id=1, type_id=p, quantity=stock, location_id=S, site_id=S))
        if runs:
            _job(seeded, 9000 + n, p, runs, minutes_ago=job_age)
    seeded.commit()
    planner.observe(seeded)
    seeded.commit()
    model = json.loads(re.search(r'id="pn-model">(.*?)</script>', client.get("/industry/build/plan").text, re.S).group(1))["tiles"]
    first = planner.started(seeded)[0]["steps"][str(one)]["takes"]
    for p, (stock, need_one, need_two, _runs) in zip(parts, _PARTS_EVENING):
        assert first[str(p)] == need_one
        if not need_two:
            continue
        from_hangar, tile = min(need_two, stock - need_one), model[str(p)]
        assert (tile["qty"], tile["used"], tile["coming"], tile["short"]) == (need_two, from_hangar, need_two - from_hangar, 0), (p, tile)
        assert tile["says"] == ("In stock" if from_hangar == need_two else "Building"), (p, tile["says"])
    assert sum(model[str(p)]["says"] == "Building" for p in parts if str(p) in model) == 8
    # ...and the second hull is not "ready to go": the Build step says it waits for those eight
    assert "Waiting on 8 running</i>" in client.get("/industry/build/build").text


def test_a_part_says_what_is_still_to_start_under_it():
    """The mark on a tile counts the made parts below that are to be reacted, to be built or
    running. A covered part needs nothing below it, so what is under that one is not counted."""
    from app.services import planner

    def t(kind="made", short=0, coming=0, act="manufacturing", ins=()):
        return {"kind": kind, "short": short, "coming": coming, "act": act, "ins": list(ins)}
    tiles = {"f1": t("final", short=1, ins=["part", "stocked"]), "part": t(short=5, ins=["gel", "fibre", "ore", "done"]),
             "stocked": t(ins=["gel"]), "gel": t(short=2, act="reaction", ins=["fuel", "fibre"]), "fibre": t(coming=9, act="reaction", ins=["hidden"]),
             "fuel": t(short=1), "done": t(ins=["hidden"]), "hidden": t(short=3, act="reaction"), "ore": t("buy", short=7)}
    assert planner.work_below(tiles) == {"part": {"react": 1, "build": 1, "run": 1}, "gel": {"react": 0, "build": 1, "run": 1}}


def test_a_building_tile_carries_the_times_of_the_jobs_it_waits_for(client, seeded, monkeypatch):
    """The tile gets start and end of its running jobs, soonest first and only as many as its
    need takes; the page turns them into the filling bar, the countdown and the local time."""
    import json
    import re
    from datetime import timedelta
    from app.db import utcnow
    from app.models import IndustryJob
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    assert csrf
    for jid, runs in ((701, 15), (702, 15), (703, 30)):
        _job(seeded, jid, PART, runs)
    now = utcnow().replace(microsecond=0)
    for jid, hours in ((701, 9), (702, 3), (703, 30)):
        j = seeded.get(IndustryJob, jid)
        j.start_date, j.end_date = now - timedelta(hours=1), now + timedelta(hours=hours)
    seeded.commit()
    page = client.get("/industry/build/plan").text
    tile = json.loads(re.search(r'id="pn-model">(.*?)</script>', page, re.S).group(1))["tiles"][str(PART)]
    t = lambda h: int((now + timedelta(hours=h)).timestamp())      # noqa: E731
    assert tile["coming"] == 20 and tile["run"] == [[t(-1), t(3)], [t(-1), t(9)]]      # the third job is not needed for the twenty
    assert "/static/times.js" in page
    js = client.get("/static/plan.js").text
    assert all(r[2] == "" for r in tile["card"])                                       # a name and a value, nothing beside them
    # the bar's front is the time run, inside a track as wide as what the jobs cover; no badge
    assert "data-job-bar" in js and "data-job-left" in js and "pn-bd" not in js
    assert "if (run && window.cmassTimes) window.cmassTimes.apply(el)" in js             # a tile drawn by opening its parent has it at once


def test_spare_a_build_already_made_is_not_asked_for_again(client, seeded, monkeypatch):
    """A build needs twenty plates and asks for forty in all. Once its job for the forty is
    delivered, nothing is short: the twenty spare are made, not waiting for a second job.
    With half of the forty delivered, the other half is still to make."""
    from app.models import IndustryJob
    from app.services import mfg, mfg_supply as supply, planner
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "make": "40"})
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Hulls"})
    shelf = {}
    monkeypatch.setattr(supply, "stock_by_site", lambda _db, *_a, **_k: {(1, 1): dict(shelf)})

    def now():
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        data.update(planner.holds(seeded, data))
        return mfg.compute(seeded, data).plan

    def to_make(p):
        return sum(st.runs for st in p.steps if st.type_id == PART)

    def delivered(job_id, runs):
        _job(seeded, job_id, PART, runs)
        planner.observe(seeded)
        seeded.commit()
        seeded.delete(seeded.get(IndustryJob, job_id))
        seeded.commit()
        shelf[PART] = shelf.get(PART, 0) + runs
        planner.observe(seeded)
        seeded.commit()

    assert to_make(now()) == 40
    delivered(901, 20)
    p = now()
    assert to_make(p) == 20 and p.more[PART] == 20
    delivered(902, 20)
    p = now()
    assert to_make(p) == 0 and p.more[PART] == 20 and p.more_done[PART] == 20 and p.demand[PART] == 40
    tile = next(t for t in _model(_steps(client, "plan"))["tiles"].values() if t["id"] == PART)
    assert (tile["short"], tile["state"]) == (0, "stock")
    assert ["Spare made", "20", ""] in tile["card"] and ["Still short", "0", ""] in tile["card"]
    # some of the forty already sit in hulls that are being built: the count stays right
    shelf[PART] = 25
    assert to_make(now()) == 0

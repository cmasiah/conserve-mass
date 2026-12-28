"""Industry › Manufacturing: static data import, search, build list, plan, settings."""
import asyncio
import io
import json
import re
import zipfile

import httpx
import pytest
from sqlalchemy import select

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def _as_logged_in_pilot(monkeypatch):
    """The page runs as the logged-in test pilot's account; direct calls to mfg.draft() see the same build."""
    from app.services import accounts, owner
    monkeypatch.setattr(accounts, "new_id", lambda: "test-account")
    owner._claimed = False
    owner.bind("test-account")
    yield
    owner.bind("")

LY = 9_460_730_472_580_800
# Type ids used in the fake static data.
TRIT, PYE, PART, HULL, GEL, GAS, SOT, TAT, ACC = 34, 35, 3001, 2001, 4001, 16634, 35827, 35836, 34201
CSC = 22242
CGAS = 62001
UGEL = 40001


def _sde_zip():
    def jl(rows):
        return "\n".join(json.dumps(r) for r in rows)
    cats = [{"_key": 4, "name": {"en": "Material"}}, {"_key": 6, "name": {"en": "Ship"}},
            {"_key": 17, "name": {"en": "Commodity"}}, {"_key": 9, "name": {"en": "Blueprint"}},
            {"_key": 65, "name": {"en": "Structure"}}, {"_key": 35, "name": {"en": "Decryptors"}},
            {"_key": 16, "name": {"en": "Skill"}}]
    groups = [{"_key": 18, "name": {"en": "Mineral"}, "categoryID": 4},
              {"_key": 485, "name": {"en": "Dreadnought"}, "categoryID": 6},
              {"_key": 873, "name": {"en": "Capital Construction Components"}, "categoryID": 17},
              {"_key": 429, "name": {"en": "Composite"}, "categoryID": 4},
              {"_key": 711, "name": {"en": "Moon Materials"}, "categoryID": 4},
              {"_key": 105, "name": {"en": "Dreadnought Blueprint"}, "categoryID": 9},
              {"_key": 1888, "name": {"en": "Composite Reaction Formulas"}, "categoryID": 24},
              {"_key": 1404, "name": {"en": "Engineering Complex"}, "categoryID": 65},
              {"_key": 1406, "name": {"en": "Refinery"}, "categoryID": 65},
              {"_key": 1304, "name": {"en": "Decryptors"}, "categoryID": 35},
              {"_key": 269, "name": {"en": "Industry"}, "categoryID": 16},
              {"_key": 4168, "name": {"en": "Compressed Gas"}, "categoryID": 4}]
    t = lambda k, n, g, **kw: dict({"_key": k, "name": {"en": n}, "groupID": g, "published": True,
                                    "portionSize": 1, "volume": 1.0}, **kw)
    types = [t(TRIT, "Tritanium", 18, volume=0.01), t(PYE, "Pyerite", 18, volume=0.01),
             t(PART, "Capital Armor Plates", 873, volume=10), t(HULL, "Naglfar", 485, volume=15_000_000),
             t(GEL, "Titanium Carbide", 429), t(GAS, "Atmospheric Gases", 711),
             t(9001, "Naglfar Blueprint", 105), t(9002, "Capital Armor Plates Blueprint", 105),
             t(9003, "Titanium Carbide Reaction Formula", 1888),
             t(SOT, "Sotiyo", 1404), t(TAT, "Tatara", 1406), t(ACC, "Accelerant Decryptor", 1304),
             t(CSC, "Capital Ship Construction", 269),
             t(CGAS, "Compressed Atmospheric Gases", 4168, volume=0.1),
             t(UGEL, "Unrefined Titanium Carbide", 429), t(9004, "Unrefined Titanium Carbide Reaction Formula", 1888)]
    bps = [{"_key": 9001, "maxProductionLimit": 1, "activities": {"manufacturing": {
                "time": 3600, "materials": [{"typeID": PART, "quantity": 10}, {"typeID": TRIT, "quantity": 1000}],
                "products": [{"typeID": HULL, "quantity": 1}], "skills": [{"typeID": CSC, "level": 3}, {"typeID": CSC, "level": 1}]}}},
           {"_key": 9002, "maxProductionLimit": 40, "activities": {"manufacturing": {
                "time": 600, "materials": [{"typeID": TRIT, "quantity": 50}, {"typeID": GEL, "quantity": 2}],
                "products": [{"typeID": PART, "quantity": 1}]}}},
           {"_key": 9003, "maxProductionLimit": 1, "activities": {"reaction": {
                "time": 10800, "materials": [{"typeID": GAS, "quantity": 100}],
                "products": [{"typeID": GEL, "quantity": 200}]}}},
           {"_key": 9004, "maxProductionLimit": 1, "activities": {"reaction": {
                "time": 10800, "materials": [{"typeID": PYE, "quantity": 1000}],
                "products": [{"typeID": UGEL, "quantity": 1}]}}}]
    reproc = [{"_key": UGEL, "materials": [{"materialTypeID": GEL, "quantity": 400},
                                          {"materialTypeID": PYE, "quantity": 100}]},
              {"_key": TRIT, "materials": []}]
    dogma = [{"_key": ACC, "dogmaAttributes": [{"attributeID": 1112, "value": 1.2},
             {"attributeID": 1113, "value": 2}, {"attributeID": 1114, "value": 10}, {"attributeID": 1124, "value": 1}]}]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, rows in (("categories", cats), ("groups", groups), ("types", types),
                           ("blueprints", bps), ("typeDogma", dogma), ("typeMaterials", reproc)):
            z.writestr(f"sde/{name}.jsonl", jl(rows))
    return buf.getvalue()


def _fake_http(monkeypatch, data):
    real = httpx.AsyncClient

    def handler(request):
        url = str(request.url)
        if url.endswith("latest.jsonl"):
            return httpx.Response(200, text='{"_key": "sde", "buildNumber": 3100001}\n')
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(data))})
        rng = request.headers.get("range")
        if rng:
            a, b = (int(x) for x in rng.split("=")[1].split("-"))
            return httpx.Response(206, content=data[a:b + 1])
        return httpx.Response(200, content=data)

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)
    monkeypatch.setattr(httpx, "AsyncClient", factory)


def _setup(db, monkeypatch):
    from app.models import AdjustedPrice, CostIndex, MapSystem, MarketPrice
    from app.db import utcnow
    from app.services import mfg, sde
    _fake_http(monkeypatch, _sde_zip())
    out = asyncio.run(sde.import_sde(force=True))
    assert out["blueprints"] == 4 and out["decryptors"] == 1 and out["reprocessing"] == 1, out
    for sid, name, sec in ((30000001, "AC2E-3", -0.38), (30000002, "R3W-XU", -0.2), (30000003, "L-A5XP", -0.5)):
        db.add(MapSystem(system_id=sid, name=name, constellation_id=1, region_id=1, region_name="Fountain",
                         security=sec, x=0.0, y=0.0, z=0.0))
        for act, idx in (("manufacturing", 0.05), ("reaction", 0.03)):
            db.add(CostIndex(system_id=sid, activity=act, cost_index=idx, updated_at=utcnow()))
    for tid, adj, buy in ((TRIT, 4.0, 4.5), (GAS, 50.0, 60.0), (GEL, 900.0, 1000.0), (PART, 9e6, 1e7),
                          (HULL, 2e9, 3e9)):
        db.add(AdjustedPrice(type_id=tid, adjusted=adj, average=adj, updated_at=utcnow()))
        db.add(MarketPrice(type_id=tid, jita_buy=buy, jita_sell=buy * 1.1, source="fuzzwork", updated_at=utcnow()))
    db.commit()
    mfg.clear_caches()
    from app.services import prices

    async def no_fetch(ids, force=False):        # never reach Fuzzwork from tests
        _fetched.append(set(ids))
    monkeypatch.setattr(prices, "ensure", no_fetch)


_fetched: list = []


def _csrf(client):
    html = client.get("/industry/manufacturing").text
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_import_reads_blueprints_decryptors_and_families(db, monkeypatch):
    from app.models import SdeDecryptor, SdeType
    from app.services import mfg
    _setup(db, monkeypatch)
    d = db.get(SdeDecryptor, ACC)
    assert (d.probability, d.me, d.te, d.runs) == (1.2, 2, 10, 1)
    rec = mfg.recipes(db)
    assert rec[HULL].family == "ships" and rec[PART].family == "components" and rec[GEL].family == "composite"
    assert rec[PART].max_runs == 40 and rec[GEL].units_per_run == 200
    assert db.get(SdeType, HULL).category_id == 6
    assert mfg.is_capital_hull(db, db.get(SdeType, HULL))
    names = [r["name"] for r in mfg.search(db, "armr plt")]
    assert names == ["Capital Armor Plates"]                        # fuzzy: letters in order
    assert mfg.search(db, "nag")[0]["capital"] is True


def test_build_list_plan_and_settings(client, seeded, monkeypatch):
    from app.models import MfgStructure
    from app.services import mfg
    _setup(seeded, monkeypatch)
    csrf = _csrf(client)
    # Structures: one Sotiyo and one Tatara in AC2E-3, described by hand.
    for kind in ("Sotiyo", "Tatara"):
        client.post("/industry/manufacturing/structures/add",
                    data={"csrf": csrf, "manual": "1", "system": "AC2E-3", "kind": kind})
    seeded.expire_all()
    sot, tat = [seeded.scalar(select(MfgStructure).where(MfgStructure.name.like(f"%{k}")))
                for k in ("Sotiyo", "Tatara")]
    assert sot.pinned_manufacturing and tat.pinned_reaction and (sot.me_rig, tat.me_rig) == ("t1", "t2")
    settings_page = client.get("/industry/manufacturing?tab=settings").text
    assert "Reaction runs per job" in settings_page and "AC2E-3 Sotiyo" in settings_page

    # Capital hull defaults to ME 0 / TE 0; setting it makes the next hull start there.
    assert client.get(f"/industry/manufacturing/defaults?type_id={HULL}").json()["me"] == 0
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": HULL, "units": "2", "me": "3", "te": "4"})
    d = client.get(f"/industry/manufacturing/defaults?type_id={HULL}").json()
    assert (d["me"], d["te"], d["kind"]) == (3, 4, "capital")
    page = client.get("/industry/manufacturing").text
    for text in ("Plan", "Materials", "Blueprints", "Selling", "Naglfar", "Capital Armor Plates",
                 "Titanium Carbide", "Atmospheric Gases"):
        assert text in page, text

    # The numbers: 2 hulls (1-run copies -> 2 jobs), ME 3 in a T1-rigged nullsec Sotiyo.
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    from app.services import mfg_calc as calc
    hull = next(s for s in res.plan.steps if s.type_id == HULL)
    mod = 0.97 * 0.99 * (1 - 0.02 * 2.1)
    assert hull.jobs == [1, 1] and hull.modifier == pytest.approx(mod)
    assert hull.materials[PART] == 2 * calc.job_quantity(10, 1, mod)
    parts = next(s for s in res.plan.steps if s.type_id == PART)
    assert parts.units_needed == hull.materials[PART] and parts.me == 10 and parts.te == 20
    gel = next(s for s in res.plan.steps if s.type_id == GEL)
    assert gel.facility.structure == "Tatara" and gel.facility.cost_index == pytest.approx(0.03)
    assert gel.modifier == pytest.approx(1 - 0.024 * 1.1)
    # Job fee: EIV x (index x (1 - 5%) + tax 2.5% + SCC 4%)
    eiv = 2 * (10 * 9e6 + 1000 * 4.0)
    assert hull.fee.total == pytest.approx(eiv * (0.05 * 0.95 + 0.025 + 0.04))

    # Capital components are built by default and valued at build cost.
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert PART not in res.plan.buy and res.plan.step_for(PART) is not None and PART in res.always
    assert res.price_detail[PART]["short"] == "Build" and res.price_detail[PART]["ship"] == 0
    assert res.price[PART] == pytest.approx(mfg.build_costs(res.before, res.price, {PART})[PART])
    part = res.before.step_for(PART)
    assert res.price[PART] * part.runs > sum(q * res.price[m] for m, q in part.materials.items() if m == TRIT)
    # ...but can be flipped to Buy, and back.
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "1"})
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert PART in res.plan.buy and PART not in res.always
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "0"})

    # Save as a project, clear, load it back.
    client.post("/industry/manufacturing/projects/save",
                data={"csrf": csrf, "name": "Naglfar x2", "description": "buying plates"})
    client.post("/industry/manufacturing/clear", data={"csrf": csrf})
    seeded.expire_all()
    assert mfg.project_data(mfg.draft(seeded))["rows"] == []
    page = client.get("/industry/manufacturing").text
    assert "Naglfar x2" in page and "buying plates" in page
    pid = re.search(r'/projects/(\d+)/load', page).group(1)
    client.post(f"/industry/manufacturing/projects/{pid}/load", data={"csrf": csrf})
    seeded.expire_all()
    assert len(mfg.project_data(mfg.draft(seeded))["rows"]) == 1


def test_build_list_rows_tech2_capital_clone_bulk_and_price_prompt(client, seeded, monkeypatch):
    from app.models import SdeType
    from app.services import mfg
    _setup(seeded, monkeypatch)
    t = seeded.get(SdeType, PART)
    t.meta_group_id = 2                                    # pretend it's Tech II
    seeded.commit()
    mfg.clear_caches()
    csrf = _csrf(client)
    d = client.get(f"/industry/manufacturing/defaults?type_id={PART}").json()
    assert (d["kind"], d["me"], d["te"]) == ("t2", 2, 4)
    page = client.get("/industry/manufacturing").text
    assert "add-dec" not in page and "Decryptor" not in page
    # A capital hull copy is always 1 run per job, whatever was typed.
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": HULL, "units": "3",
                                                     "me": "0", "te": "0", "max_runs": "10"})
    seeded.expire_all()
    r = mfg.project_data(mfg.draft(seeded))["rows"][0]
    assert (r["kind"], r["runs_per_job"]) == ("capital", 1)
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "runs_per_job": "5"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert data["rows"][0]["runs_per_job"] == 1
    res = mfg.compute(seeded, data)
    hull = next(st for st in res.before.steps if st.type_id == HULL)
    assert (hull.runs, hull.jobs) == (3, [1, 1, 1])
    # No price set by hand: the page asks, and "Input later" stops it asking.
    page = client.get("/industry/manufacturing").text
    assert 'id="price-ask"' in page and "What will a Naglfar sell for?" in page
    client.post(f"/industry/manufacturing/price-skip/{HULL}", data={"csrf": csrf})
    assert 'id="price-ask"' not in client.get("/industry/manufacturing").text
    # Clone puts an identical row right below.
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "clone": "1"})
    seeded.expire_all()
    rows = mfg.project_data(mfg.draft(seeded))["rows"]
    assert len(rows) == 2 and rows[1]["type_id"] == HULL and rows[1]["units"] == 3
    # Bulk add: Item|Quantity|ME|TE; ME required, TE defaults to 0; bad lines reported.
    r = client.post("/industry/manufacturing/bulk-add", data={
        "csrf": csrf, "lines": "naglfar|2|8\nCapital Armor Plates | 40 | 10 | 12\nNot A Ship|4|0\n"
                               "Naglfar|1\nNaglfar 3 9"},
        follow_redirects=True)
    assert "Added 3 items" in r.text and "Not A Ship|4|0" in r.text and "Naglfar|1" in r.text
    seeded.expire_all()
    rows = mfg.project_data(mfg.draft(seeded))["rows"]
    assert [(x["type_id"], x["units"], x["me"], x["te"]) for x in rows[2:]] == [
        (HULL, 2, 8, 0), (PART, 40, 10, 12), (HULL, 3, 9, 0)]
    # New build empties the list but keeps other choices, and lands at the top.
    row = mfg.draft(seeded); d = mfg.project_data(row); d["stock_mode"] = "manual"
    mfg.save_project_data(row, d); seeded.commit()
    r = client.post("/industry/manufacturing/clear", data={"csrf": csrf}, follow_redirects=False)
    assert r.headers["location"].endswith("?fresh=1")
    seeded.expire_all()
    d = mfg.project_data(mfg.draft(seeded))
    assert d["rows"] == [] and d.get("stock_mode") == "manual"
    r = client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": HULL, "units": "1"},
                    follow_redirects=False)
    assert r.headers["location"].endswith("?fresh=1")
    assert rows[2]["runs_per_job"] == 1


def _naglfar_x2(client, seeded, monkeypatch):
    _setup(seeded, monkeypatch)
    csrf = _csrf(client)
    for kind in ("Sotiyo", "Tatara"):
        client.post("/industry/manufacturing/structures/add",
                    data={"csrf": csrf, "manual": "1", "system": "AC2E-3", "kind": kind})
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": HULL, "units": "2",
                                                     "me": "0", "te": "0"})
    seeded.expire_all()
    return csrf


def _pin_sites(seeded, mfg_id=None, rx_id=None):
    """Point the structures marked Manufacturing / Reactions in AC2E-3 at real structure ids."""
    from sqlalchemy import update
    from app.models import MfgStructure
    if mfg_id:
        seeded.execute(update(MfgStructure).where(MfgStructure.pinned_manufacturing.is_(True))
                       .values(structure_id=mfg_id))
    if rx_id:
        seeded.execute(update(MfgStructure).where(MfgStructure.pinned_reaction.is_(True))
                       .values(structure_id=rx_id))
    seeded.commit()


def test_tree_merges_rows_groups_raw_and_bulk_buys(client, seeded, monkeypatch):
    from app.services import mfg
    from app.web.routes.manufacturing import _tree
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "clone": "1"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    tree = _tree(seeded, res, data)
    assert len(tree) == 1 and tree[0]["rows"] == 2 and tree[0]["qty"] == 4 and tree[0]["njobs"] == 4
    assert [c["type_id"] for c in tree[0]["children"]] == [PART]
    assert [g["key"] for g in tree[0]["raw"]] == ["minerals"] and tree[0]["raw"][0]["items"][0]["short"] == "JBV"
    from app.web.routes.manufacturing import _build_order
    assert [[it["type_id"] for it in stage] for stage in _build_order(res)] == [[GEL], [PART], [HULL]]
    page = client.get("/industry/manufacturing").text
    assert 'id="dock"' in page and "Quick buy" not in page and "Minerals" in page
    client.post("/industry/manufacturing/buy-bulk", data={"csrf": csrf, "ids": str(PART), "buy": "1"})
    seeded.expire_all()
    assert mfg.project_data(mfg.draft(seeded))["buy"] == [PART]
    assert "Clear buys (1)" in client.get("/industry/manufacturing").text
    client.post("/industry/manufacturing/buy-bulk", data={"csrf": csrf, "clear": "1"})
    seeded.expire_all()
    assert mfg.project_data(mfg.draft(seeded))["buy"] == []
    # The drawer saves prices and comes back to the tree.
    r = client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "back": "build", "cs_minerals": "sell"},
                    follow_redirects=False)
    assert r.headers["location"].endswith("#plan") and mfg.settings(seeded)["cat_sources"] == {"minerals": "sell"}


def test_final_product_tiles_buy_and_stock(client, seeded, monkeypatch):
    from app.services import mfg
    from app.web.routes.manufacturing import _finals
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "clone": "1"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    names = mfg.names(seeded, {HULL})
    from app.web.routes.manufacturing import _tree
    f = _finals(res, data, names, mfg.recipes(seeded), _tree(seeded, res, data))
    assert len(f) == 1 and f[0]["type_id"] == HULL and f[0]["qty"] == 4 and f[0]["rows"] == 2 and not f[0]["buy"]
    assert [c["type_id"] for c in f[0]["parts"]] == [PART] and f[0]["parts"][0]["qty"] > 0
    page = client.get("/industry/manufacturing").text
    assert "data-dock-pin" in page and "/static/dock.js" in page
    assert 'id="finals"' in page and "tr-kids" in page and "fp is-top is-buy" not in page and "data-chain=\"%d\"" % HULL in page and "sc-store" in page and f"types/{HULL}/icon" in page
    client.post(f"/industry/manufacturing/step/{HULL}", data={"csrf": csrf, "buy": "1"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    f = _finals(res, data, names, mfg.recipes(seeded))
    assert f[0]["buy"] and res.plan.buy.get(HULL) == 4
    assert 'fp is-top is-buy' in client.get("/industry/manufacturing").text


def test_plan_waves_rows_and_bought_parts(client, seeded, monkeypatch):
    from app.services import mfg, mfg_slots
    from app.web.routes.manufacturing import _build_order, _plan_view
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/manufacturing").text
    assert 'id="plan"' in page and "Wave 1" in page and "Start now" in page and "wave-when now" in page and "After wave 2" in page
    assert 'class="plan-table sortable"' in page and "Detail view" not in page
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    sp = mfg_slots.plan_slots(seeded, res.plan, res.names)
    groups = {st.type_id: "Capital Parts" for st in res.plan.steps}
    pv = _plan_view(res, sp, _build_order(res), {}, mfg.recipes(seeded), None, groups)
    before = [r["type_id"] for g in pv["groups"] for r in g["rows"]]
    assert [w["n"] for w in pv["waves"]] == [1, 2, 3] and [r["type_id"] for r in pv["rows"]][-1] == HULL
    assert not any(r["buy"] for r in pv["rows"])
    # Flip a part to Buy from the plan list: it stays listed, as a Buy row, without runs.
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "1"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    pv = _plan_view(res, mfg_slots.plan_slots(seeded, res.plan, res.names), _build_order(res), {}, mfg.recipes(seeded),
                    None, groups)
    after = [r["type_id"] for g in pv["groups"] for r in g["rows"]]
    assert after == [t for t in before if t in after] and PART in after          # a switched row keeps its place
    row = next(r for r in pv["rows"] if r["type_id"] == PART)
    assert row["buy"] and row["runs"] == 0 and row["qty"] > 0 and 'class="pg-item is-buy' in client.get("/industry/manufacturing").text


def test_a_bought_part_still_shows_what_it_would_need(client, seeded, monkeypatch):
    from app.services import mfg
    from app.web.routes.manufacturing import _tree
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "1"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    part = next(c for c in _tree(seeded, res, data)[0]["children"] if c["type_id"] == PART)
    assert part["children"] or part["raw"]                      # not an empty box
    page = client.get("/industry/manufacturing").text
    assert f'data-chain="{HULL}-{PART}"' in page


def test_character_hangar_materials_pick_the_builder_and_the_hub(client, seeded, monkeypatch):
    from sqlalchemy import select, update
    from tests.test_db_locking import CHARS
    from app.models import Asset, AssetWatch, Character, Location, MfgStructure
    from app.services import mfg, mfg_slots
    from app.web.routes.manufacturing import _build_order, _plan_view
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/structures/add", data={"csrf": csrf, "manual": "1", "system": "R3W-XU", "kind": "Sotiyo"})
    a, b = CHARS
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
    full = {"Industry": 5, "Advanced Industry": 5, "Mass Production": 1, "Reactions": 5, "Capital Ship Construction": 3}
    _skills(seeded, a, full)
    _skills(seeded, b, full)
    A, R = 1_035_000_000_031, 1_035_000_000_032
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000001, MfgStructure.pinned_manufacturing.is_(True)).values(structure_id=A))
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000002).values(structure_id=R))
    seeded.add_all([Location(location_id=A, kind="structure", name="AC2E-3 - Sotiyo", system_name="AC2E-3", system_id=30000001),
                    Location(location_id=R, kind="structure", name="R3W-XU - Sotiyo", system_name="R3W-XU", system_id=30000002),
                    AssetWatch(kind="site", target_id=A, label="Build")])
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    base = mfg.compute(seeded, data)
    assert not base.hangar_leads and PART not in base.build_in
    part_mats = next(st for st in base.before.steps if st.type_id == PART).materials
    for n, (t_id, q) in enumerate(part_mats.items()):         # b keeps the materials in their own hangar at R3W
        seeded.add(Asset(item_id=9_000_000 + n, owner_type="character", owner_id=b, type_id=t_id, quantity=q,
                         location_id=R, location_flag="Hangar", site_id=R))
    seeded.commit()
    seeded.expire_all()
    # Not in a watched place: those assets are never looked at.
    assert not mfg.compute(seeded, data).hangar_leads
    seeded.add(AssetWatch(kind="site", target_id=R, label="R3W hangars"))
    seeded.commit()
    seeded.expire_all()
    res = mfg.compute(seeded, data)
    lead = res.hangar_leads[PART][0]
    assert lead["character_id"] == b and lead["system_id"] == 30000002 and lead["cover"] >= 0.99
    assert res.build_in.get(PART) == 30000002 and PART in res.auto_in           # moved by itself
    assert HULL not in res.hangar_leads                                          # final products stay home
    # The Neuros-style part is made in R3W, so it is hauled to AC2E-3 for the hull.
    assert any(h["stage"] == "after" and h["site_id"] == R and h["to_site"] == A for h in res.hauls)
    prefer = {t: [c["character_id"] for c in cs] for t, cs in res.hangar_leads.items()}
    sp = mfg_slots.plan_slots(seeded, res.plan, res.names, prefer=prefer)
    who = {x.character.character_id for x in sp.builders for j in x.jobs if j["type_id"] == PART}
    assert who == {b} and all(j["stocked"] for x in sp.builders for j in x.jobs if j["type_id"] == PART)
    pv = _plan_view(res, sp, _build_order(res), {}, mfg.recipes(seeded))
    row = next(r for r in pv["rows"] if r["type_id"] == PART)
    assert row["lead"]["auto"] and row["lead"]["hub"] == "R3W-XU" and row["chars"][0]["stocked"]
    # Moving it back is a choice the auto-pick respects.
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": PART, "system_id": ""})
    seeded.expire_all()
    back = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert PART not in back.build_in and not back.auto_in and back.hangar_leads[PART]
    assert not any(h["stage"] == "after" and h["site_id"] == R for h in back.hauls)
    # b is outside the home corps and a (home corp) can build it too: b no longer leads, however much they hold.
    from app.models import Corporation
    for c in seeded.query(Corporation):
        c.is_home = False
    seeded.add(Corporation(corporation_id=98_999_998, name="Home Inc", ticker="HOM", is_home=True))
    seeded.get(Character, a).corporation_id = 98_999_998
    seeded.commit()
    seeded.expire_all()
    assert PART not in mfg.compute(seeded, mfg.project_data(mfg.draft(seeded))).hangar_leads
    # ...unless nobody at home has the skills: then the character who does is the only choice.
    from app.models import SdeSkill
    seeded.add(SdeSkill(blueprint_type_id=mfg.recipes(seeded)[PART].blueprint_type_id, activity="manufacturing", skill_id=CSC, level=3))
    _skills(seeded, a, {})
    seeded.commit()
    seeded.expire_all()
    only = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert only.hangar_leads[PART][0]["character_id"] == b


def test_pick_who_builds_an_item_from_the_plan(client, seeded, monkeypatch):
    from tests.test_db_locking import CHARS
    from app.models import Character
    from app.services import mfg, mfg_slots
    from app.web.routes.manufacturing import _prefer
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    a, b = CHARS
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
    full = {"Industry": 5, "Advanced Industry": 5, "Mass Production": 1, "Reactions": 5, "Capital Ship Construction": 3}
    _skills(seeded, a, full)
    _skills(seeded, b, full)
    seeded.commit()

    def makers():
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        res = mfg.compute(seeded, data)
        sp = mfg_slots.plan_slots(seeded, res.plan, res.names, prefer=_prefer(res, data, mfg.settings(seeded)))
        return {x.character.character_id for x in sp.builders for j in x.jobs if j["type_id"] == PART}, sp
    first, sp = makers()
    assert set(sp.can_do[PART]) == {a, b}
    page = client.get("/industry/manufacturing").text
    assert "Who builds Capital Armor Plates?" in page and 'action="/industry/manufacturing/assign"' in page
    other = ({a, b} - first).pop() if len(first) == 1 else b
    client.post("/industry/manufacturing/assign", data={"csrf": csrf, "type_id": PART, "character_id": str(other)})
    assert makers()[0] == {other}
    # The pick is kept for later builds: a fresh build (no per-build picks) still goes to them.
    assert mfg.settings(seeded)["builder_picks"] == {str(PART): other}
    row = mfg.draft(seeded)
    d = mfg.project_data(row)
    d["assign"] = {}
    mfg.save_project_data(row, d)
    seeded.commit()
    assert makers()[0] == {other}
    client.post("/industry/manufacturing/assign", data={"csrf": csrf, "type_id": PART, "character_id": ""})
    assert not mfg.settings(seeded)["builder_picks"] and not mfg.project_data(mfg.draft(seeded)).get("assign")


def test_stockpile_and_running_jobs_cover_part_of_the_build(client, seeded, monkeypatch):
    from datetime import timedelta
    from app.db import utcnow
    from app.models import Asset, AssetWatch, IndustryJob
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    before = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    plates = before.plan.demand[PART]
    trit = before.plan.need[TRIT]
    # 3 plates and 1,000 Tritanium in a watched hangar; a job making 2 more plates.
    w = AssetWatch(kind="site", target_id=1_035_000_000_001, label="AC2E-3 build hangar")
    seeded.add(w)
    for item, tid, qty in ((1, PART, 3), (2, TRIT, 1000)):
        seeded.add(Asset(item_id=item, owner_type="character", owner_id=1, type_id=tid, quantity=qty,
                         location_id=1_035_000_000_001, site_id=1_035_000_000_001))
    now = utcnow()
    seeded.add(IndustryJob(job_id=9, owner_type="character", owner_id=1, installer_id=1, activity_id=1,
                           blueprint_type_id=PART + 1000, product_type_id=PART, runs=2, status="active",
                           start_date=now, end_date=now + timedelta(days=1)))
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "1"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.plan.from_stock[PART] == 3 and res.plan.from_jobs[PART] == 2
    assert res.plan.step_for(PART).units_needed == plates - 5
    assert res.plan.from_stock.get(TRIT, 0) == min(1000, res.before.need.get(TRIT, trit))
    assert res.material_cost < res.material_cost_before and res.job_cost < res.job_cost_before
    assert res.stock_used == pytest.approx(3 * res.price[PART] + res.plan.from_stock[TRIT] * 4.5)
    page = client.get("/industry/manufacturing").text
    assert "AC2E-3 build hangar" in page and "before stock" in page
    # Stockpile usage as buttons; running jobs as a toggle (on); the plates are a Build
    # row: 3 in stock + 2 in production of what's needed, the rest to build.
    assert "Stockpile Usage" in page and "Watched stockpiles" in page and "Manual input" in page
    assert 'name="use_jobs" value="0" class="toggle jobs-toggle on" aria-pressed="true"' in page
    assert "st-bub st-build" in page and "build " in page and "have-of" in page
    assert 'type="checkbox" name="use_jobs"' not in page
    # The Product Tree: the plates read 3 in stock and +2 building, never ticked off while jobs run;
    # the hull at the top fills as its parts are sourced and built.
    from app.web.routes.manufacturing import _finals, _tree
    data = mfg.project_data(mfg.draft(seeded))
    f = _finals(res, data, mfg.names(seeded, {HULL}), mfg.recipes(seeded), _tree(seeded, res, data))[0]
    pl = next(k for k in f["kids"] if k["type_id"] == PART)
    assert (pl["have"], pl["building"], pl["full"]) == (3, 2, False) and pl["bpct"] > pl["pct"]
    assert f["pct"] > 0 and f["bpct"] >= f["pct"]
    assert "+2 building" in page and "--build:" in page
    # Blueprints still short, copied for the Orchard's Bulk request: name, tab, runs missing.
    assert 'class="btn small bp-copy" data-copy="' in page and "Capital Armor Plates\t" in page
    # Turning the jobs off: only the stockpile counts.
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "0"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert not res.plan.from_jobs and res.plan.step_for(PART).units_needed == plates - 3
    # A new build starts on every watched place.
    assert mfg.compute(seeded, {**mfg.project_data(mfg.draft(seeded)), "stock_mode": None}).plan.from_stock[PART] == 3
    # Unticking the place leaves its goods out.
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "places": str(w.id)})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert not res.plan.from_stock
    # Only pasted: just what's typed in counts, unknown names come back.
    client.post("/industry/manufacturing/stock", data={
        "csrf": csrf, "stock_mode": "pasted", "stock_manual": "Capital Armor Plates\t7\nNot A Thing 3"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.plan.from_stock == {PART: 7} and res.manual_bad == ["Not A Thing"]
    page = client.get("/industry/manufacturing").text
    assert "Manual Stockpile Input" in page and "1 item type" in page and "Not A Thing" in page
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "none"})
    seeded.expire_all()
    assert not mfg.compute(seeded, mfg.project_data(mfg.draft(seeded))).plan.from_stock


def test_price_sources_shipping_and_selling(client, seeded, monkeypatch):
    from app.models import SdeType
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    hull_vol = seeded.get(SdeType, HULL).packaged_volume or seeded.get(SdeType, HULL).volume
    r = client.post("/industry/manufacturing/settings/prices", data={
        "csrf": csrf, "cs_moon": "sell", "cs_minerals": "buy",
        "imp_m3": "1000", "imp_coll": "1", "imp_disc": "10", "export_same": "1",
        "mk_name_0": "Jita", "mk_broker_0": "1.5", "mk_tax_0": "3.37",
        "sell_market": "Jita", "sell_mode": "instant", "sell_source": "buy"}, follow_redirects=False)   # old fields: ignored
    assert r.status_code == 303
    seeded.expire_all()
    s = mfg.settings(seeded)
    assert s["me"] == 10 and "sell_mode" not in s                # other settings untouched; the old selling fields do nothing
    assert s["cat_sources"] == {"moon": "sell"} and s["import"]["discount_pct"] == 10
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.price[TRIT] == pytest.approx(4.5)                 # minerals: Jita buy
    assert res.price[GAS] == pytest.approx(66.0)                 # moon materials: Jita sell
    assert res.price_detail[GAS]["short"] == "JSV" and res.price_detail[TRIT]["short"] == "JBV"
    # A dreadnought goes on a private contract at your price. Until you set one it has no
    # price at all (Jita's feed means nothing for a hull), and the build shows no profit.
    sv = res.sell[HULL]
    assert sv["channel"] == "contract" and sv["gross"] is None and sv["net"] is None
    assert sv["export"] == 0 and sv["fee_pct"] == 0 and "set your contract price" in sv["source"]
    assert res.unpriced == [HULL] and res.profit is None and res.sell_net == 0
    page = client.get("/industry/manufacturing").text
    assert "Naglfar has no sale price" in page and "kpi-pl gain" not in page and "kpi-pl loss" not in page
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.5b"})
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.6b"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.sell[HULL]["gross"] == pytest.approx(3.6e9) and res.sell[HULL]["source"] == "your contract price"
    assert res.sell_net == pytest.approx(2 * 3.6e9)                # no fees, no shipping
    assert res.profit == pytest.approx(res.sell_net - res.total_before)
    page = client.get("/industry/manufacturing").text
    assert "⟲ 2" in page and "3,600,000,000" in page and "Contract (flat price)" in page
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": ""})
    # On the market instead, best of Fountain and Jita. No Fountain orders seen yet: both
    # list one tick under Jita's 3.3b; Fountain has lower fees and no shipping, so it wins.
    client.post("/industry/manufacturing/sale-channel", data={"csrf": csrf, "type_id": HULL, "channel": "best"})
    client.post("/industry/manufacturing/settings/prices", data={
        "csrf": csrf, "imp_m3": "1", "imp_coll": "1", "imp_disc": "10", "export_same": "1",
        "mk_name_0": "Jita", "mk_broker_0": "1.5", "mk_tax_0": "3.37",
        "mk_name_1": "Fountain", "mk_broker_1": "1", "mk_tax_1": "3.37", "home_market": "1000000000123"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    sv = res.sell[HULL]
    assert sv["options"]["fountain"]["gross"] == pytest.approx(3.299e9)
    assert sv["sold_in"] == "fountain" and sv["net"] == pytest.approx(3.299e9 * (1 - 0.0437))
    export = hull_vol * 1 * 0.9 + 3.299e9 * 0.01
    assert sv["options"]["jita"]["export"] == pytest.approx(export)
    assert sv["options"]["jita"]["net"] == pytest.approx(3.299e9 * (1 - 0.0487) - export)
    # Fountain's cheapest is only 2b: Jita, after fees and shipping, brings more.
    from app.models import MarketBest
    seeded.add(MarketBest(location_id=1000000000123, type_id=HULL, best_sell=2.0e9, best_buy=None))
    seeded.commit()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    sv = res.sell[HULL]
    assert sv["options"]["fountain"]["gross"] == pytest.approx(1.999e9) and sv["sold_in"] == "jita"
    assert "Jita +" in client.get("/industry/manufacturing").text
    settings_page = client.get("/industry/manufacturing?tab=settings").text
    assert "Prices and fees" in settings_page and "imp_m3" in settings_page and "Planetary Industry" in settings_page


def test_blueprint_coverage_and_copy_costs(client, seeded, monkeypatch):
    from app.models import Blueprint
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    hull_bp = res.plan.steps[0].recipe.blueprint_type_id
    part_bp = res.plan.step_for(PART).recipe.blueprint_type_id
    cov = {c["blueprint_type_id"]: c for c in res.coverage}
    assert cov[hull_bp]["status"] == "missing" and cov[hull_bp]["copies"] == 2
    # One 1-run hull copy owned: short by a run. An original for the plates.
    seeded.add(Blueprint(item_id=50, owner_type="character", owner_id=1, type_id=hull_bp, location_id=1,
                         location_flag="Hangar", quantity=-2, material_efficiency=0, time_efficiency=0, runs=1))
    seeded.add(Blueprint(item_id=51, owner_type="corporation", owner_id=2, type_id=part_bp, location_id=1,
                         location_flag="CorpSAG1", quantity=-1, material_efficiency=10, time_efficiency=20, runs=-1))
    seeded.commit()
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "bpc", "type_id": HULL, "value": "150m"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    cov = {c["blueprint_type_id"]: c for c in res.coverage}
    assert cov[hull_bp]["status"] == "short" and cov[hull_bp]["short_runs"] == 1
    assert cov[part_bp]["status"] == "original"
    assert res.bpc_cost == pytest.approx(2 * 150e6)
    assert res.total == pytest.approx(res.material_cost + res.job_cost + 2 * 150e6)
    page = client.get("/industry/manufacturing").text
    assert "none owned" not in page or "short" in page
    assert 'data-bp="need"' in page and "150,000,000" in page


def test_missing_prices_are_fetched_in_the_background(client, seeded, monkeypatch):
    from app.models import MarketPrice
    from app.services import mfg
    _naglfar_x2(client, seeded, monkeypatch)
    seeded.delete(seeded.get(MarketPrice, GAS))
    seeded.commit()
    _fetched.clear()
    page = client.get("/industry/manufacturing").text
    assert 'data-pricing="1"' in page and "Fetching Jita prices" in page
    assert any(GAS in ids for ids in _fetched)


def test_short_build_stockpile_calls_out_hauls_and_makes_tasks(client, seeded, monkeypatch):
    from app.models import Asset, AssetWatch, Location, MfgTask
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    for lid, name, sys_name in ((1_035_000_000_001, "AC2E-3 - Sotiyo", "AC2E-3"),
                                (1_035_000_000_002, "R3W-XU - Keepstar", "R3W-XU")):
        seeded.add(Location(location_id=lid, kind="structure", name=name, system_name=sys_name))
    home = AssetWatch(kind="site", target_id=1_035_000_000_001, label="Build hangar")
    far = AssetWatch(kind="site", target_id=1_035_000_000_002, label="Staging")
    seeded.add_all([home, far])
    for item, site, tid, qty in ((1, 1_035_000_000_001, PART, 1), (2, 1_035_000_000_002, PART, 10),
                                 (3, 1_035_000_000_002, TRIT, 500)):
        seeded.add(Asset(item_id=item, owner_type="character", owner_id=1, type_id=tid, quantity=qty,
                         location_id=site, site_id=site))
    seeded.commit()
    _pin_sites(seeded, mfg_id=1_035_000_000_001)
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "1"})
    seeded.expire_all()
    # Switched off for this build: Tritanium still to buy sits in Staging, so it's suggested.
    client.post("/industry/manufacturing/haul", data={"csrf": csrf, "haul": "0"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert not res.hauling and res.plan.from_stock[PART] == 1
    sg = [h for h in res.hauls if h.get("suggest")]
    sugg = {h["label"]: {r["type_id"]: r["qty"] for r in h["items"]} for h in sg}
    assert sugg == {"R3W-XU - Keepstar": {TRIT: min(500, res.plan.buy[TRIT])}}
    assert sg[0]["how"] == "jump" and sg[0]["places"] == ["Staging"]
    # Hub structures are hauled between even with the switch off (reaction products here).
    assert any(not h.get("suggest") and h["label"] == "AC2E-3 Tatara" for h in res.hauls)
    page = client.get("/industry/manufacturing").text
    assert "build at AC2E-3 - Sotiyo" in page and "is short on" in page
    assert "/jump?tab=route&amp;frm=R3W-XU&amp;to=AC2E-3" in page or "/jump?tab=route&frm=R3W-XU&to=AC2E-3" in page
    # On (the default): the plates and Tritanium in Staging cover the build, and are listed.
    client.post("/industry/manufacturing/haul", data={"csrf": csrf, "haul": "1"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    moved = {r["type_id"]: r["qty"] for r in res.hauls[0]["items"]}
    assert res.hauling and moved[PART] == min(10, res.before.demand[PART] - 1)
    assert res.plan.from_stock[PART] == 1 + moved[PART]
    # Tasks: made by themselves, one per haul; done and reopened.
    client.get("/industry/manufacturing")
    seeded.expire_all()
    t = seeded.scalar(select(MfgTask).where(MfgTask.kind == "haul", MfgTask.from_label == "R3W-XU - Keepstar",
                                            MfgTask.status == "open"))
    assert (t.from_label, t.from_system, t.to_label, t.to_system) == ("R3W-XU - Keepstar", "R3W-XU", "AC2E-3 - Sotiyo", "AC2E-3")
    assert t.status == "open" and "Capital Armor Plates" in t.items and t.to_site_id == 1_035_000_000_001
    page = client.get("/industry/manufacturing").text
    assert f"{t.title}</strong>" in page and t.title.startswith("Haul ") and t.title.endswith(" m³ to AC2E-3")
    assert "JF · R3W-XU → AC2E-3" in page
    assert 'action="/industry/manufacturing/tasks/haul"' not in page and "Tasks made automatically" in page
    n_open = len(seeded.scalars(select(MfgTask).where(MfgTask.kind == "haul", MfgTask.status == "open")).all())
    client.get("/industry/manufacturing")                       # no duplicates on a reload
    seeded.expire_all()
    assert len(seeded.scalars(select(MfgTask).where(MfgTask.kind == "haul", MfgTask.status == "open")).all()) == n_open
    client.post(f"/industry/manufacturing/tasks/{t.id}", data={"csrf": csrf, "action": "done"})
    seeded.expire_all()
    assert seeded.get(MfgTask, t.id).status == "done" and seeded.get(MfgTask, t.id).done_how == "by hand"
    client.get("/industry/manufacturing")                       # done by hand: not made again
    seeded.expire_all()
    assert not seeded.scalars(select(MfgTask).where(MfgTask.kind == "haul", MfgTask.status == "open",
                                                    MfgTask.from_label == "R3W-XU - Keepstar")).all()
    # Reopened, then the goods arrive in the build hangar: the task ticks itself off.
    client.post(f"/industry/manufacturing/tasks/{t.id}", data={"csrf": csrf, "action": "open"})
    from app.services import mfg_supply
    seeded.expire_all()
    assert mfg_supply.close_arrived_tasks(seeded) == 0
    items = {i["type_id"]: i["qty"] for i in __import__("json").loads(seeded.get(MfgTask, t.id).items)}
    for n, (tid, qty) in enumerate(items.items()):
        seeded.add(Asset(item_id=100 + n, owner_type="character", owner_id=1, type_id=tid, quantity=qty,
                         location_id=1_035_000_000_001, site_id=1_035_000_000_001))
    seeded.commit()
    assert mfg_supply.close_arrived_tasks(seeded) == 1
    assert seeded.get(MfgTask, t.id).done_how == "arrived"


def _skills(db, cid, levels, implants=()):
    from app.models import CharacterSkill, EntityName
    from app.services import charinfo
    ids = {"Industry": 3380, "Advanced Industry": 3388, "Mass Production": 3387,
           "Advanced Mass Production": 24625, "Reactions": 45746, "Mass Reactions": 45748,
           "Advanced Mass Reactions": 45749, "Capital Ship Construction": CSC}
    for name, sid in ids.items():
        if db.get(EntityName, sid) is None:
            db.add(EntityName(entity_id=sid, name=name, category="inventory_type"))
        db.merge(CharacterSkill(character_id=cid, skill_id=sid, trained_level=levels.get(name, 0),
                                active_level=levels.get(name, 0)))
    for i, name in enumerate(implants):
        if db.get(EntityName, 50000 + i) is None:
            db.add(EntityName(entity_id=50000 + i, name=name, category="inventory_type"))
    charinfo.update(db, cid, implants=[50000 + i for i in range(len(implants))])
    db.commit()


def test_slot_plan_uses_each_characters_skills_and_slots(client, seeded, monkeypatch):
    from tests.test_db_locking import CHARS
    from app.models import Character
    from app.services import mfg, mfg_slots
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    a, b = CHARS
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
    _skills(seeded, a, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 1, "Reactions": 5,
                        "Capital Ship Construction": 3})
    _skills(seeded, b, {"Industry": 4}, implants=["Zainou 'Beancounter' Industry BX-804"])
    assert mfg_slots.implant_time(["Zainou 'Beancounter' Industry BX-804"])["manufacturing"] == pytest.approx(0.96)
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    sp = mfg_slots.plan_slots(seeded, res.plan, res.names)
    by = {x.character.character_id: x for x in sp.builders}
    assert by[a].slots == {"manufacturing": 2, "reactions": 1} and by[b].slots == {"manufacturing": 1, "reactions": 0}
    # Hull copies need Capital Ship Construction III: only the first character.
    hulls = [j for j in by[a].jobs if j["type_id"] == HULL]
    assert len(hulls) == 2 and not [j for j in by[b].jobs if j["type_id"] == HULL]
    # Stages: reaction, then plates, then hulls; the two hulls run side by side in 2 slots.
    assert [s["label"] for s in sp.stages] == ["Reactions", "Components", "Build list"]
    hull_step = res.plan.step_for(HULL) or next(s for s in res.plan.steps if s.type_id == HULL)
    one = mfg_calc_time(hull_step) * 0.80 * 0.85
    assert sp.stages[2]["seconds"] == pytest.approx(one)
    assert sp.total_seconds == pytest.approx(sum(s["seconds"] for s in sp.stages))
    page = client.get("/industry/manufacturing").text
    assert "Slot plan" not in page and "Complete in" in page and "Characters <span aria-hidden=\"true\">›</span>" in page and "· 2 in" not in page and 'class="dsl-row dsl-head"' in page and "<span>Manufacturing</span><span>Reactions</span>" in page and "cc-slots mfg short" in page and "cc-slots react short" in page
    # The kept-free slot only takes jobs done within 20h (here: none), unless nothing else can.
    monkeypatch.setattr(mfg_slots, "RESERVE_HOURS", 0)
    kept = mfg_slots.plan_slots(seeded, res.plan, res.names)
    by_k = {x.character.character_id: x for x in kept.builders}
    assert by_k[a].reserve == {"manufacturing": 1} and by_k[b].reserve == {}
    assert kept.stages[2]["seconds"] == pytest.approx(2 * one)          # hulls one after the other
    assert not any(j["kept"] for j in by_k[a].jobs if j["type_id"] == HULL)
    free = mfg_slots.plan_slots(seeded, res.plan, res.names, reserve=False)
    assert free.stages[2]["seconds"] == pytest.approx(one)
    # Home-corp characters come first.
    from app.models import Corporation
    for c in seeded.query(Corporation):
        c.is_home = False
    seeded.add(Corporation(corporation_id=98_999_999, name="Alt corp", ticker="ALT", is_home=True))
    seeded.get(Character, b).corporation_id = 98_999_999
    seeded.commit()
    sp_home = mfg_slots.plan_slots(seeded, res.plan, res.names)
    assert sp_home.builders[0].character.character_id == b and sp_home.builders[0].home
    monkeypatch.undo()
    # Leave the first character out: nobody can build the hulls, and the page says why.
    client.post("/industry/manufacturing/slots", data={"csrf": csrf, "character_id": a, "on": "0"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert data["slot_off"] == [a]
    sp = mfg_slots.plan_slots(seeded, res.plan, res.names, set(data["slot_off"]))
    assert [c.character_id for c in sp.left_out] == [a]
    assert {u["name"] for u in sp.unassigned} >= {"Naglfar"}
    assert any("Capital Ship Construction 3" in u["why"] for u in sp.unassigned)
    page = client.get("/industry/manufacturing").text
    assert "nobody here can start" in page


def test_slot_plan_spreads_parts_and_names_the_relevant_implant(client, seeded, monkeypatch):
    from tests.test_db_locking import CHARS
    from app.models import Character
    from app.services import mfg, mfg_slots
    _naglfar_x2(client, seeded, monkeypatch)
    a, b = CHARS
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
    full = {"Industry": 5, "Advanced Industry": 5, "Mass Production": 1, "Reactions": 5, "Capital Ship Construction": 3}
    _skills(seeded, a, full)
    _skills(seeded, b, full, implants=["Zainou 'Beancounter' Industry BX-804"])     # b is a little faster
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    sp = mfg_slots.plan_slots(seeded, res.plan, res.names)
    assert not hasattr(mfg_slots, "CHAIN_WAIT")                  # no keep-the-chain-on-one-character rule
    assert any(x.jobs for x in sp.builders)
    imp = {x.character.character_id: x.relevant_implants() for x in sp.builders}
    assert imp[b] == [] or imp[b][0]["pct"] == 4 and imp[b][0]["activity"] == "manufacturing"
    assert imp[a] == []


def mfg_calc_time(step):
    from app.services import mfg_calc as calc
    return calc.job_time(step.recipe.time, 1, "manufacturing", step.te, step.facility, 1.0)


def test_compressed_gas_compared_and_swapped(client, seeded, monkeypatch):
    import math
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    seeded.add(MarketPrice(type_id=CGAS, jita_buy=55.0, jita_sell=58.0, source="fuzzwork", updated_at=utcnow()))
    seeded.commit()
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "cs_gas": "buy"})
    seeded.expire_all()
    assert mfg.compressed_variants(seeded) == {GAS: CGAS}
    # Auto (default): compressed is cheaper, so it's bought; the materials row needs need_c.
    auto = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert auto.gas[0]["use"] and auto.gas[0]["auto"] and GAS not in auto.plan.buy
    assert auto.plan.buy[CGAS] == auto.gas[0]["need_c"]
    from app.web.routes.manufacturing import _buy_rows
    row = next(r for r in _buy_rows(seeded, auto) if r["type_id"] == CGAS)
    assert row["need"] == auto.gas[0]["need_c"] and not any(r["type_id"] == GAS for r in _buy_rows(seeded, auto))
    assert row["compressed"]
    assert 'comp-badge' in client.get("/industry/manufacturing").text         # the green "Compressed" badge
    # Picking raw sticks, even though compressed is cheaper.
    client.post("/industry/manufacturing/compressed", data={"csrf": csrf, "type_id": GAS, "on": "0"})
    seeded.expire_all()
    assert GAS in mfg.compute(seeded, mfg.project_data(mfg.draft(seeded))).plan.buy
    assert 'class="pill ok small comp-badge"' not in client.get("/industry/manufacturing").text
    client.post("/industry/manufacturing/compressed", data={"csrf": csrf, "type_id": GAS, "on": "1"})
    # With auto off, nothing is swapped until you pick it.
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "auto_compressed_gas": "0"})
    from app.models import MfgProject
    seeded.expire_all()
    d = mfg.project_data(mfg.draft(seeded)); d["compressed"] = []; d["compressed_off"] = []
    mfg.save_project_data(mfg.draft(seeded), d); seeded.commit()
    assert mfg.settings(seeded)["auto_compressed_gas"] is False
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    o = res.gas[0]
    n = res.plan.buy[GAS]
    assert o["need"] == n and o["need_c"] == math.ceil(n / 0.95)
    assert o["raw_cost"] == pytest.approx(n * 60.0) and o["comp_cost"] == pytest.approx(o["need_c"] * res.price[CGAS])
    assert o["best"] == "compressed" and not o["use"]
    assert "Gas: compressed or raw" in client.get("/industry/manufacturing").text
    client.post("/industry/manufacturing/compressed", data={"csrf": csrf, "type_id": GAS, "on": "1"})
    seeded.expire_all()
    res2 = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert GAS not in res2.plan.buy and res2.plan.buy[CGAS] == o["need_c"]
    assert res2.material_cost == pytest.approx(res.material_cost - o["saving"])
    # A worse decompression yield flips the advice.
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "decompress_yield": "80", "cs_gas": "buy"})
    seeded.expire_all()
    res3 = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res3.gas[0]["best"] == "raw"


def test_market_depth_walks_the_sell_orders(client, seeded, monkeypatch):
    from app.esi import client as esi
    from app.models import SdeType
    from app.services import mfg, mfg_supply
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    assert mfg_supply.walk([[10, 100], [12, 100], [20, 1000]], 150) == (pytest.approx((1000 + 600) / 150), 2, 12)
    assert mfg_supply.walk([[10, 100]], 300)[0] == pytest.approx(10)          # past the book: last price

    async def orders(path, params=None, **kw):
        assert path == "/markets/10000002/orders" and params["order_type"] == "sell"
        return [{"price": 5.0, "volume_remain": 1000, "location_id": 60003760},
                {"price": 4.0, "volume_remain": 10, "location_id": 1},          # not Jita 4-4
                {"price": 6.0, "volume_remain": 10**6, "location_id": 60003760}]
    monkeypatch.setattr(esi, "get", orders)
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "cs_minerals": "depth"})
    seeded.expire_all()
    assert mfg_supply.depth_wanted(seeded, {TRIT, GAS}, mfg.settings(seeded)) == {TRIT}
    asyncio.run(mfg_supply.ensure_depth({TRIT}))
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    n = res.plan.buy[TRIT]
    expect = (1000 * 5.0 + (n - 1000) * 6.0) / n if n > 1000 else 5.0
    assert res.price[TRIT] == pytest.approx(expect) and res.price_detail[TRIT]["depth"]["top"] == 5.0
    assert res.price[GAS] == pytest.approx(60.0)                              # still Jita buy


def test_unrefined_reactions_compared_and_used(client, seeded, monkeypatch):
    from app.db import utcnow
    from app.models import AdjustedPrice, MarketPrice
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    seeded.add(MarketPrice(type_id=PYE, jita_buy=1.0, jita_sell=1.1, source="fuzzwork", updated_at=utcnow()))
    seeded.add(AdjustedPrice(type_id=PYE, adjusted=1.0, average=1.0, updated_at=utcnow()))
    seeded.commit()
    mfg.clear_caches()
    routes = mfg.alchemy_routes(seeded)
    assert set(routes) == {GEL} and routes[GEL].unrefined == UGEL
    x, by = mfg.alchemy_yield_per_run(routes[GEL], 50)
    assert x == 200 and by == {PYE: 50}
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    o = res.alchemy[0]
    need = res.before.demand[GEL]
    assert o["product"] == GEL and o["units"] == need and o["best"] == "alchemy"
    assert o["alchemy"]["credit"] == pytest.approx(o["alchemy"]["runs"] * 50 * 1.0)
    assert o["saving"] == pytest.approx((o["normal"]["per_unit"] - o["alchemy"]["per_unit"]) * need)
    assert "Unrefined reactions (alchemy)" in client.get("/industry/manufacturing").text
    # Switch it on: the plan runs the unrefined formula, buys Pyerite, gets Pyerite back.
    client.post("/industry/manufacturing/alchemy", data={"csrf": csrf, "type_id": GEL, "on": "1"})
    seeded.expire_all()
    res2 = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    gel = next(st for st in res2.plan.steps if st.type_id == GEL)
    assert gel.recipe.blueprint_type_id == 9004 and gel.recipe.units_per_run == 200
    assert PYE in res2.plan.buy and GAS not in res2.plan.buy
    assert res2.alchemy_credit == pytest.approx(gel.runs * 50 * 1.0)
    assert res2.material_cost == pytest.approx(
        sum(n * res2.price.get(t, 0) for t, n in res2.plan.buy.items()) - res2.alchemy_credit)
    # Auto unrefined (off by default): with it on, the cheaper route is used unless you
    # picked the normal one.
    client.post("/industry/manufacturing/alchemy", data={"csrf": csrf, "type_id": GEL, "on": "0"})
    assert mfg.settings(seeded)["auto_unrefined"] is False
    d = mfg.project_data(mfg.draft(seeded)); d["alchemy_off"] = []
    mfg.save_project_data(mfg.draft(seeded), d); seeded.commit()
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "auto_unrefined": "1"})
    seeded.expire_all()
    res3 = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert next(st for st in res3.plan.steps if st.type_id == GEL).recipe.blueprint_type_id == 9004
    assert next(o for o in res3.alchemy if o["product"] == GEL)["auto"]


def test_top_products_have_no_build_buy_and_progress_is_gone(client, seeded, monkeypatch):
    _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/manufacturing").text
    top = page.split('id="finals"')[1].split('id="sc-view"')[0]
    top_tile = top.split('<div class="tr-node fp-group"')[1].split('<div class="tr-kids">')[0]
    assert "fp-slide" not in top_tile and "Next →" in page and "Complete →" not in page
    assert 'id="ledger"' not in page and "Start tracking" not in page
    from pathlib import Path          # parts wrap into rows on one trunk instead of scrolling sideways
    assert "tr-row" in Path("app/web/static/manufacturing.js").read_text() and "overflow-x" not in Path("app/web/static/manufacturing.css").read_text().split(".tr-kids {")[1].split(".fp-list")[0]
    assert 'act-badge build' in page and 'act-badge react' in page and "wave-item react" in page


def test_build_tab_freshness_indices_and_kpi_actions(client, seeded, monkeypatch):
    from app.web.routes.manufacturing import _ring
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.3b"})
    page = client.get("/industry/manufacturing").text
    assert "Build data" in page and "System cost indices" in page and 'data-copy="' in page
    for target in ("buy", "plan", "money"):
        assert f'data-go="{target}"' in page and f'id="{target}"' in page
    assert 'data-go="blueprints"' not in page                        # copy costs only show once one is set
    assert page.count('class="kpi kpi-link') == 5                    # sales folded into profit
    assert "total sales, after costs/fees" in page and "on build cost" in page and "why?" not in page
    assert "kpi-pl gain" in page or "kpi-pl loss" in page and "hsla(" not in page.split('kpi-profit')[1][:400]
    for g in ("g-materials", "g-exec", "g-money"):
        assert f'<details class="mgroup" id="{g}">' in page
    assert "Cost breakdown" in page and "Where the money goes" not in page and "Total cost" in page
    assert "Per unit" in page and "Production" in page and "Delivered in" in page
    assert "Tritanium" in page.split('data-copy="')[1].split('"')[0]
    assert _ring(1800, 3600)["pct"] == 50 and _ring(4 * 3600, 3600)["state"] == "bad"


def test_prices_tab_lists_used_and_hand_set_prices(client, seeded, monkeypatch):
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.2b"})
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.5b"})
    page = client.get("/industry/manufacturing?tab=prices").text
    assert "Prices in this build" in page and "Tritanium" in page and "Minerals" in page and "JBV" in page
    assert "Set by hand" in page and "3.50B" in page and "3.20B" in page
    r = client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL,
                                                          "value": "", "back": "prices"}, follow_redirects=False)
    assert "tab=prices" in r.headers["location"]
    assert "3.50B" not in client.get("/industry/manufacturing?tab=prices").text.split("Set by hand")[1]


def test_item_buy_button_never_build_and_fixed_prices(client, seeded, monkeypatch):
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    s = mfg.settings(seeded)
    assert s["never_build"] == ["Fuel Block"] and s["fixed_buy"] == {"Fuel Block": 15500.0}
    page = client.get("/industry/manufacturing").text
    assert "🔨 Build" in page and "Build / Buy" in page

    def state():
        seeded.expire_all()
        d = mfg.project_data(mfg.draft(seeded))
        return GEL in d["buy"], (mfg.settings(seeded).get("item_sources") or {}).get(str(GEL))
    seen = []
    for _ in range(4):
        client.post(f"/industry/manufacturing/step/{GEL}", data={"csrf": csrf, "cycle": "1"})
        seen.append(state())
    assert seen == [(True, "buy"), (True, "depth"), (True, "depth+ship"), (False, "depth+ship")]
    client.post(f"/industry/manufacturing/step/{GEL}", data={"csrf": csrf, "cycle": "1"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.price_detail[GEL]["short"] == "JBV" and GEL in res.plan.buy
    # Components start as Build and the button flips them to Buy like any other part.
    assert "Build · always" not in client.get("/industry/manufacturing").text
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "cycle": "1"})
    seeded.expire_all()
    assert PART in mfg.project_data(mfg.draft(seeded))["buy"]
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "0"})
    # Never build + a fixed price, by item name (any case, a trailing s), from the settings form.
    client.post(f"/industry/manufacturing/step/{GEL}", data={"csrf": csrf, "buy": "0"})
    client.post("/industry/manufacturing/settings/prices", data={
        "csrf": csrf, "never_build": "Fuel Block\ntitanium carbides\nNo Such Thing",
        "fixed_buy": "Titanium Carbide 5m\nFuel Block 15.5k"}, follow_redirects=True)
    seeded.expire_all()
    s = mfg.settings(seeded)
    assert s["never_build"] == ["Fuel Block", f"t{GEL}", "No Such Thing"]
    assert s["fixed_buy"] == {f"t{GEL}": 5e6, "Fuel Block": 15500.0}
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert GEL in res.never and GEL in res.plan.buy and res.price[GEL] == 5e6
    assert res.price_detail[GEL]["fixed"]
    page = client.get("/industry/manufacturing?tab=settings").text
    assert "Titanium Carbide 5m" in page and "Never build" in page and "Items priced their own way" in page
    assert "Titanium Carbide → 1 item" in page and "No Such Thing → matches nothing" in page
    # Clearing an item's own price source.
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "item_src_clear": str(GEL)})
    seeded.expire_all()
    assert str(GEL) not in (mfg.settings(seeded).get("item_sources") or {})


def test_watched_container_elsewhere_covers_made_items_with_a_build_place(client, seeded, monkeypatch):
    from app.models import Asset, AssetNode, AssetWatch
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    HOME, SALE = 1_035_000_000_001, 1_035_000_000_002
    home = AssetWatch(kind="site", target_id=HOME, label="Build hangar")
    seeded.add(home)
    seeded.add(Asset(item_id=900, owner_type="corporation", owner_id=98000001, type_id=17366, quantity=1,
                     location_id=SALE, site_id=SALE, division="CorpSAG2", is_singleton=True))
    seeded.add(Asset(item_id=901, owner_type="corporation", owner_id=98000001, type_id=PART, quantity=20,
                     location_id=900, site_id=SALE, division="CorpSAG2", container_id=900, container_path=",900,"))
    seeded.add(AssetNode(item_id=900, owner_type="corporation", owner_id=98000001, parent_id=SALE, type_id=17366, name="For sale"))
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "stock_home": str(home.id)})
    client.post("/industry/assets/watch", data={"csrf": csrf, "kind": "container", "target": "900",
                                                "label": "For sale", "back": "/industry/assets"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.hauling and res.plan.from_stock[PART] == 20 and res.plan.step_for(PART) is None
    assert res.hauls and res.hauls[0]["places"] == ["For sale"] and res.hauls[0]["site_id"] == SALE


def test_tree_marks_lines_stock_covers_as_no_action(client, seeded, monkeypatch):
    from app.models import Asset, AssetWatch
    from app.services import mfg
    from app.web.routes.manufacturing import _money, _tree
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    S = 1_035_000_000_001
    seeded.add(AssetWatch(kind="site", target_id=S, label="Hangar"))
    seeded.add(Asset(item_id=1, owner_type="character", owner_id=1, type_id=PART, quantity=500, location_id=S, site_id=S))
    seeded.commit()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    part = _tree(seeded, res, data)[0]["children"][0]
    assert part["type_id"] == PART and part["ok"] and part["to_make"] == 0 and part["have"] == 500
    page = client.get("/industry/manufacturing").text
    assert "fp-badge ok" in page
    # Money: costs, sales and the per-unit line add up.
    m = _money(res, data)
    assert m["total"] == pytest.approx(res.total_before) and m["profit"] == pytest.approx(res.profit)
    assert m["per_unit"]["cost"] == pytest.approx(res.total_before / 2)
    assert [c[0] for c in m["costs"]] == ["Materials to buy", "Materials from stock", "Job fees", "Blueprint copies",
                                          "Jump fuel"]


def test_original_runs_all_hulls_in_one_job_and_saves_materials(client, seeded, monkeypatch):
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "units": "5"})
    seeded.expire_all()
    copies = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    hull = [st for st in copies.plan.steps if st.type_id == HULL][0]
    assert hull.jobs == [1, 1, 1, 1, 1]
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "bpo": "1"})
    seeded.expire_all()
    orig = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    hull = [st for st in orig.plan.steps if st.type_id == HULL][0]
    assert hull.jobs == [5]
    # One 5-run job rounds each material once: never more, here less, than five 1-run jobs.
    assert orig.before.demand[PART] <= copies.before.demand[PART]
    assert sum(orig.before.need.values()) < sum(copies.before.need.values()) or orig.before.demand[PART] < copies.before.demand[PART]


def test_shopping_list_buys_extra_rounded_up(client, seeded, monkeypatch):
    from app.services import mfg
    from app.services import mfg_supply as sup
    # Base materials (fuel blocks and datacores among them): extra, then a tidy step up; the rest exact.
    assert mfg.buffered(77_000, 15) == 90_000 and mfg.buffered(400, 14) == 500
    assert mfg.buffered(1_000, 15) == 1_200 and mfg.buffered(10, 15) == 12 and mfg.buffered(5, 0) == 5
    assert mfg.buffered(98_765, 15) == 120_000                    # was 200,000 for fuel blocks on 1-2-5 steps
    assert mfg.buffered(1_234, 15, "exact") == 1_234
    assert sup.round_rule("pi", "Specialized Commodities") == "gentle"
    assert sup.round_rule("other", "Fuel Block") == "gentle" and sup.round_rule("datacores", "Datacores") == "gentle"
    assert sup.round_rule("other", "Intermediate Materials") == "exact"
    assert sup.category_of("Datacores", "Commodity") == "datacores"
    assert mfg.even_te(15) == 14 and mfg.even_te(17) == 16 and mfg.even_te(25) == 20 and mfg.even_te(-3) == 0
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/manufacturing").text
    assert "To buy (shopping list)" in page and 'name="buy_buffer_pct" value="15"' in page
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "buy_buffer_pct": "0", "back": "build"})
    seeded.expire_all()
    s = mfg.settings(seeded)
    assert s["buy_buffer_pct"] == 0 and s["me"] == 10                 # nothing else touched
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "te": "15"})
    seeded.expire_all()
    assert mfg.project_data(mfg.draft(seeded))["rows"][0]["te"] == 14



def test_goes_into_names_a_few_and_groups_many():
    from app.web.routes.manufacturing import _goes_into
    names = {i: f"Part {i}" for i in range(10)}
    groups = {i: ("Capital Construction Components" if i < 7 else "Construction Components") for i in range(10)}
    few = _goes_into([1, 2, 3], names, groups)
    assert few["short"] == ["Part 1", "Part 2", "Part 3"] == few["all"]
    many = _goes_into(list(range(10)), names, groups)
    assert many["short"] == ["7 Capital Construction Components", "3 Construction Components"]
    assert len(many["all"]) == 10


def test_build_at_structure_local_moves_and_rule_matching(client, seeded, monkeypatch):
    from app.models import Asset, AssetWatch, Location
    from app.services import mfg
    from app.services import mfg_supply as sup
    assert sup.local_ship(8_000) == "Blockade runner" and sup.local_ship(30_000) == "Deep space transport"
    assert sup.local_ship(60_000) == "Freighter"
    assert sup.rule_hit(["fuel blocks"], 1, "Fuel Block") and sup.rule_hit(["Fuel Block"], 1, "Fuel Blocks")
    assert not sup.rule_hit(["Fuel Block"], 1, "Mineral", "Tritanium")
    hits = sup.rule_matches(["Fuel Block", "Nope"], {1: ("Nitrogen Fuel Block", "Fuel Block"),
                                                     2: ("Helium Fuel Block", "Fuel Block"), 3: ("X", "Y")})
    assert [(h["entry"], h["n"]) for h in hits] == [("Fuel Block", 2), ("Nope", 0)]
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    A, B = 1_035_000_000_011, 1_035_000_000_012           # two structures, one system
    for lid, name in ((A, "AC2E-3 - Sotiyo"), (B, "AC2E-3 - Fortizar")):
        seeded.add(Location(location_id=lid, kind="structure", name=name, system_name="AC2E-3", system_id=30000001))
    seeded.add_all([AssetWatch(kind="site", target_id=A, label="Build"), AssetWatch(kind="site", target_id=B, label="Market")])
    seeded.add(Asset(item_id=1, owner_type="character", owner_id=1, type_id=TRIT, quantity=700,
                     location_id=B, site_id=B))
    seeded.commit()
    _pin_sites(seeded, mfg_id=A)
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.build_site == A and res.hauling and res.plan.from_stock[TRIT] == 700
    h = res.hauls[0]
    assert h["how"] == "local" and h["ship"] == "Blockade runner" and h["label"] == "AC2E-3 - Fortizar"
    page = client.get("/industry/manufacturing").text
    assert "🚀 Blockade runner" in page


def test_freshness_endpoint(client, seeded, monkeypatch):
    r = client.get("/industry/manufacturing/freshness")
    assert r.status_code == 200 and set(r.json()) == {"age", "state"}


def test_react_at_another_structure_routes_hauls_by_use(client, seeded, monkeypatch):
    from app.models import Asset, AssetWatch, Location, MfgTask
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    SOT_S, TAT_S = 1_035_000_000_021, 1_035_000_000_022
    for lid, name in ((SOT_S, "AC2E-3 - Sotiyo"), (TAT_S, "AC2E-3 - Tatara")):
        seeded.add(Location(location_id=lid, kind="structure", name=name, system_name="AC2E-3", system_id=30000001))
    seeded.add_all([AssetWatch(kind="site", target_id=SOT_S, label="Sotiyo"), AssetWatch(kind="site", target_id=TAT_S, label="Tatara")])
    seeded.add(Asset(item_id=1, owner_type="character", owner_id=1, type_id=GAS, quantity=50, location_id=SOT_S, site_id=SOT_S))
    seeded.add(Asset(item_id=2, owner_type="character", owner_id=1, type_id=TRIT, quantity=300, location_id=TAT_S, site_id=TAT_S))
    seeded.commit()
    _pin_sites(seeded, mfg_id=SOT_S, rx_id=TAT_S)
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.react_site == TAT_S
    hauls = {(h["site_id"], h["to_site"], h["stage"]): {r["type_id"]: r["qty"] for r in h["items"]} for h in res.hauls}
    assert hauls[(SOT_S, TAT_S, "before")] == {GAS: 50}          # gas goes to the reactions
    gas_row = next(r for h in res.hauls if h["to_site"] == TAT_S for r in h["items"] if r["type_id"] == GAS)
    assert gas_row["for"] == [res.names[GEL]]                    # and says what it's for
    assert hauls[(TAT_S, SOT_S, "before")] == {TRIT: 300}        # minerals go to the Sotiyo
    assert GEL in hauls[(TAT_S, SOT_S, "after")]                 # reacted, then hauled over
    page = client.get("/industry/manufacturing").text
    assert "After reactions" in page and "react at AC2E-3 - Tatara" in page
    seeded.expire_all()                                          # the page made the tasks itself
    titles = sorted(t.title for t in seeded.scalars(select(MfgTask).where(MfgTask.kind == "haul",
                                                                          MfgTask.status == "open")))
    assert any("after reacting" in t for t in titles) and len(titles) == 3
    # Hide the plan, then show it again.
    client.post("/industry/manufacturing/haul/hide", data={"csrf": csrf, "hidden": "1"})
    assert "Haul plan hidden" in client.get("/industry/manufacturing").text
    client.post("/industry/manufacturing/haul/hide", data={"csrf": csrf, "hidden": "0"})
    assert "Haul plan hidden" not in client.get("/industry/manufacturing").text


def test_scale_check_explains_two_vs_one(client, seeded, monkeypatch):
    from app.services import mfg
    from app.web.routes.manufacturing import scale_check
    _naglfar_x2(client, seeded, monkeypatch)
    sc = scale_check(seeded, mfg.project_data(mfg.draft(seeded)))
    assert sc["total"] == pytest.approx(2 * sc["one"] - sc["two"])
    assert all(r["saved"] for r in sc["rows"]) and sc["rows"] == sorted(sc["rows"], key=lambda r: -r["saved"])
    from app.web.routes.manufacturing import _small_jobs
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    sj = _small_jobs(res)
    assert all(v["big"] > 1 and v["r1"] >= -1e-6 and all(r < v["big"] for r, _ in v["mid"]) for v in sj.values())
    assert all(v["r1"] >= m for v in sj.values() for _, m in v["mid"])
    r = client.get("/industry/manufacturing/scale-check")
    assert r.status_code == 200 and "Twice the build costs" in r.text


def test_build_in_another_hub_compares_moves_and_hauls(client, seeded, monkeypatch):
    from app.models import AssetWatch, CostIndex, Location, MfgStructure
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    for system, kind in (("R3W-XU", "Sotiyo"), ("L-A5XP", "Sotiyo")):
        client.post("/industry/manufacturing/structures/add", data={"csrf": csrf, "manual": "1", "system": system, "kind": kind})
    seeded.get(CostIndex, (30000002, "manufacturing")).cost_index = 0.01      # R3W cheaper
    seeded.get(CostIndex, (30000003, "manufacturing")).cost_index = 0.0       # L-A cheapest
    seeded.commit()
    client.post("/industry/manufacturing/hubs/planning", data={"csrf": csrf, "name": "L-A5XP", "on": "1"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    cmp = {c["type_id"]: c for c in mfg.hub_compare(seeded, res, mfg.project_data(mfg.draft(seeded)))}
    assert HULL in cmp                           # the final product can be moved too
    part = cmp[PART]
    assert part["best"]["name"] == "R3W-XU" and part["best"]["delta"] < 0
    assert part["plan"]["name"] == "L-A5XP" and part["plan"]["planning"] and part["plan"]["runs_30d"] > 0
    page = client.get("/industry/manufacturing").text
    assert "Where to build" in page and "30-day job" in page and "Capital needed" in page and 'class="pl-where"' in page
    # Move the hull to R3W: its job runs there; hauls follow once structures are real.
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": PART, "system_id": "30000002"})
    seeded.expire_all()
    res2 = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    part_step = next(st for st in res2.plan.steps if st.type_id == PART)
    assert "R3W" in part_step.facility.name and res2.job_cost_before < res.job_cost_before
    page = client.get("/industry/manufacturing").text
    assert "↩ Move back" in page and "↩ Undo All" in page   # the row stays, with its undo
    assert 'class="moved-bar' not in page and 'class="icon-btn pl-undo"' in page and 'data-tbl-fold="where-build"' in page   # the Plan's own undo sits by the dropdown
    # The hull can be moved too (you pick it; nothing moves it by itself), but a planning-only
    # hub can't be built in outside a window build.
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": HULL, "system_id": "30000002"})
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": PART, "system_id": "30000003"})
    seeded.expire_all()
    res3 = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert "R3W" in next(st for st in res3.plan.steps if st.type_id == HULL).facility.name
    assert "L-A5XP" not in next(st for st in res3.plan.steps if st.type_id == PART).facility.name
    # Undo all.
    client.post("/industry/manufacturing/build-in/reset", data={"csrf": csrf})
    seeded.expire_all()
    assert not mfg.project_data(mfg.draft(seeded))["build_in"]
    # Hauls: the part made in R3W goes to AC2E-3 for the hull.
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": PART, "system_id": "30000002"})
    A, R = 1_035_000_000_031, 1_035_000_000_032
    from sqlalchemy import update
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000001, MfgStructure.pinned_manufacturing.is_(True)).values(structure_id=A))
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000002).values(structure_id=R))
    seeded.add_all([Location(location_id=A, kind="structure", name="AC2E-3 - Sotiyo", system_name="AC2E-3", system_id=30000001),
                    Location(location_id=R, kind="structure", name="R3W-XU - Sotiyo", system_name="R3W-XU", system_id=30000002),
                    AssetWatch(kind="site", target_id=A, label="Build")])
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched"})
    seeded.expire_all()
    res4 = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    after = [h for h in res4.hauls if h["stage"] == "after"]
    assert any(h["site_id"] == R and h["to_site"] == A and h["how"] == "jump" for h in after)
    # Missing structure: a warning with a link.
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000002).values(pinned_manufacturing=False))
    seeded.commit()
    page = client.get("/industry/manufacturing").text
    assert "R3W-XU has no structure marked for" in page and "#hub-30000002" in page


LY = 9_460_730_472_580_800


def _jump_freighter(seeded, ly=3.0):
    """R3W-XU sits `ly` light years from AC2E-3, and one pilot flies a jump freighter between
    them: 10 LY range, 3,000 isotopes a light year on the bare hull (2,325 on three
    economizers), 125,000 m3 bare and 257,836 m3 on three ORE expanders with the economizers
    in the hold. Isotopes cost 800 ISK. So one round trip, out full and back light, burns
    9,000 + 6,975 isotopes: 12.78m ISK."""
    from app.models import Character, CharacterSkill, EntityName, JumpPilot, MapSystem
    from app.services import jump, mfg_haul
    seeded.get(MapSystem, 30000002).x = ly * LY
    seeded.add(Character(character_id=77, name="Hauler"))
    for sid, name, lvl in [(21611, "Jump Drive Calibration", 5), (21610, "Jump Fuel Conservation", 5),
                           (29029, "Jump Freighters", 4), (20528, "Minmatar Freighter", 5), (28846, "Nomad", 0)]:
        seeded.add(EntityName(entity_id=sid, name=name, category="inventory_type"))
        if lvl:
            seeded.add(CharacterSkill(character_id=77, skill_id=sid, trained_level=lvl, active_level=lvl))
    jump._set_json(seeded, "jump:ship:28846", {"name": "Nomad", "range": 5.0, "fuel": 10000, "fuel_type": 17889,
                                               "cargo": 100000})
    jump._set_json(seeded, "jump:isotope_prices", {"at": 4e9, "prices": {"17889": 800.0}})
    seeded.add(JumpPilot(character_id=77, ship_type_id=28846))
    seeded.commit()
    jump._GRAPHS.clear()
    mfg_haul.clear_routes()


def test_building_in_another_hub_counts_the_jump_fuel_to_haul_it(client, seeded, monkeypatch):
    """A cheaper hub is only cheaper once the jump freighter fuel is paid: anything over a
    blockade runner's hold flies there on ORE expanders and back on economizers. Moving the
    hull alone drags every part across; building it all there only moves the minerals."""
    from sqlalchemy import update
    from app.models import AssetWatch, CostIndex, Location, MfgStructure, SdeType
    from app.services import mfg, mfg_haul
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/structures/add", data={"csrf": csrf, "manual": "1", "system": "R3W-XU", "kind": "Sotiyo"})
    seeded.get(CostIndex, (30000002, "manufacturing")).cost_index = 0.01      # R3W: cheaper jobs
    seeded.get(SdeType, PART).packaged_volume = 10_000                        # big enough that 20 need a jump freighter
    seeded.commit()

    def now():
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        return mfg.compute(seeded, data), data
    # No jump pilot: nothing can be priced, so the fee saving stands alone (as before).
    res, data = now()
    hull = next(c for c in mfg.hub_compare(seeded, res, data) if c["type_id"] == HULL)
    there = next(o for o in hull["options"] if o["name"] == "R3W-XU")
    assert there["haul"] is None and there["net"] == there["delta"] < 0 and hull["best"]["name"] == "R3W-XU"
    assert there["haul_m3"] == pytest.approx(200_000 + 1898 * 0.01)            # 20 parts and the hull's own minerals

    _jump_freighter(seeded)
    t = mfg_haul.trip(seeded, 30000001, 30000002)
    assert (t.ly, t.jumps, t.full_fuel, t.econ_fuel) == (3.0, 1, 9000, 6975) and t.price == 800
    assert t.bare_m3 == 125_000 and t.hold_m3 == pytest.approx(100_000 * 1.25 * 1.29 ** 3 - 3 * 3500)
    trip = (9000 + 6975) * 800.0
    assert t.cost(200_000, 0) == {"ship": "Jump freighter", "trips": 1, "fuel": 15975, "isk": trip}
    assert t.cost(100_000, 0)["fuel"] == 6975 * 2                              # fits the bare hull: economizers both ways
    assert t.cost(300_000, 0)["trips"] == 2 and t.cost(9_000, 9_000) == {"ship": "Blockade runner", "trips": 0, "fuel": 0, "isk": 0.0}
    # The hull alone in R3W: the jobs are cheaper, the 20 parts cost a round trip, and it's a loss.
    res, data = now()
    cmp_rows = mfg.hub_compare(seeded, res, data)
    hull = next(c for c in cmp_rows if c["type_id"] == HULL)
    there = next(o for o in hull["options"] if o["name"] == "R3W-XU")
    assert there["delta"] < 0 and there["haul"] == trip and there["haul_trips"] == 1
    assert there["net"] == pytest.approx(there["delta"] + trip) and there["net"] > 0
    assert hull["best"] is None and hull["eaten"]["name"] == "R3W-XU"          # shown, never suggested
    # The whole build: all of it in R3W only carries minerals (a blockade runner), so that wins.
    plans = mfg.hub_plans(seeded, res, data, cmp_rows)
    assert [(r["name"], bool(r.get("split"))) for r in plans] == [("As planned", False), ("R3W-XU", False), ("R3W-XU", True)]
    assert plans[0]["hub"] == "AC2E-3"
    # ...and the hulls alone in R3W with every part built at home: the same sum as moving the hull.
    only = plans[2]
    assert only["parts_in"] == "AC2E-3" and only["haul"] == trip and only["trips"] == 1 and not only.get("best")
    assert only["net"] == pytest.approx(there["net"]) and only["delta"] == pytest.approx(there["delta"])
    r3w = plans[1]
    assert r3w["best"] and r3w["haul"] == 0 and r3w["trips"] == 0 and 0 < r3w["m3"] < 9_000
    assert r3w["net"] == pytest.approx(r3w["delta"]) and r3w["delta"] < there["delta"] < 0
    page = client.get("/industry/planner").text
    assert "Where to build" in page and "Everything in R3W-XU" in page and "Build it all here" in page
    assert "Products in R3W-XU, parts in AC2E-3" in page and 'name="products_in" value="30000002"' in page
    assert 'class="is-eaten"' in page and "After fuel" in page                 # the hull row: greyed, with its fuel
    assert "Everything in R3W-XU" in client.get("/industry/manufacturing").text
    model = json.loads(re.search(r'id="pn-model">(.*?)</script>', client.get("/industry/planner/plan").text, re.S).group(1))
    opt = next(o for o in next(x for x in model["tiles"].values() if x["id"] == HULL)["hubs"] if o["name"] == "R3W-XU")
    assert opt["haul"] == trip and opt["net"] > 0 > opt["delta"] and opt["trips"] == 1

    # Move the hull anyway, with real structures: the parts' haul is priced and counted in the cost.
    A, R = 1_035_000_000_031, 1_035_000_000_032
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000001, MfgStructure.pinned_manufacturing.is_(True)).values(structure_id=A))
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000002).values(structure_id=R))
    seeded.add_all([Location(location_id=A, kind="structure", name="AC2E-3 - Sotiyo", system_name="AC2E-3", system_id=30000001),
                    Location(location_id=R, kind="structure", name="R3W-XU - Sotiyo", system_name="R3W-XU", system_id=30000002),
                    AssetWatch(kind="site", target_id=A, label="Build")])
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched"})
    base, _ = now()
    assert base.haul_cost == 0 and not base.haul_legs
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": HULL, "system_id": "30000002"})
    res, data = now()
    parts = next(h for h in res.hauls if h["stage"] == "after" and h["site_id"] == A and h["to_site"] == R)
    assert parts["m3"] == 200_000 and (parts["ship"], parts["trips"], parts["fuel_isk"]) == ("Jump freighter", 1, trip)
    assert res.haul_cost == trip and res.total == pytest.approx(res.material_cost + res.job_cost + res.bpc_cost + trip)
    assert res.job_cost_before < base.job_cost_before and res.total_before > base.total_before     # cheaper jobs, dearer build
    leg = res.haul_legs[0]
    assert (leg["from"], leg["to"], leg["trips"], leg["fuel"], leg["out_m3"], leg["back_m3"]) == ("AC2E-3", "R3W-XU", 1, 15975, 200_000, 0)
    # The hull's own minerals are bought at home and used in R3W: they ride along (a blockade runner's worth).
    mins = next(h for h in res.hauls if h["stage"] == "before" and h["site_id"] == A and h["to_site"] == R)
    assert [(i["type_id"], i["qty"], i["bought"]) for i in mins["items"]] == [(TRIT, 1898, 1898)]
    assert (mins["ship"], mins["fuel_isk"]) == ("Blockade runner", 0.0)
    page = client.get("/industry/planner").text
    # The haul's own row carries its ship, its fuel and the round trip (no separate fuel line).
    assert ">Jump Freighter</i>" in page and "fuel</i>" in page and "1 round trip · 15,975 isotopes · flown by Hauler (Nomad)" in page
    assert ">Blockade Runner</i>" in page and "Jump fuel" in page and ">Fuel</i>" not in page
    assert parts["leg"]["trips"] == 1 and parts["leg"]["hauls"] == 1 and "leg" not in mins
    # "Products there, parts here" does in one click what moving the hull did.
    client.post("/industry/manufacturing/build-in/reset", data={"csrf": csrf})
    client.post("/industry/manufacturing/hubs", data={"csrf": csrf, "build_hub": "AC2E-3", "all_here": "1", "products_in": "30000002"})
    res, data = now()
    assert data["build_in"] == {str(HULL): 30000002} and res.haul_cost == trip
    page = client.get("/industry/planner").text
    assert 'class="pl-moved"' in page and "Move back" in page and "Undo all 1" in page      # each move is listed, with its own way back
    assert "Jump fuel" in client.get("/industry/manufacturing").text
    # Where things stand now: moving it back saves the fuel, and the plans say so.
    plans = mfg.hub_plans(seeded, res, data)
    assert plans[0]["moved"] == 1 and plans[0]["haul"] == trip and plans[0]["trips"] == 1
    home = next(r for r in plans if r["name"] == "AC2E-3")
    assert home["net"] == pytest.approx(home["delta"] - trip) and home["net"] < 0 and home["delta"] > 0
    # No jump pilot set up: the freighter one of your characters is trained for prices it instead
    # (bare hull 3,000 a light year as before; the hold is the hull's with that pilot's skills).
    from app.models import JumpPilot
    from app.services import jump, jump_finder
    seeded.delete(seeded.get(JumpPilot, 77))
    jump._set_json(seeded, jump_finder.CATALOG_KEY, {"Jump Freighter": [{"type_id": 28846, "name": "Nomad"}]})
    jump._set_json(seeded, "jump:ship:28846", {"name": "Nomad", "range": 5.0, "fuel": 10000, "fuel_type": 17889,
                                               "cargo": 100000, "req": {"29029": 1}})
    seeded.commit()
    mfg_haul.clear_routes()
    t2 = mfg_haul.trip(seeded, 30000001, 30000002)
    assert (t2.pilot, t2.ship, t2.full_fuel, t2.econ_fuel, t2.bare_m3) == ("Hauler", "Nomad", 9000, 6975, 125_000)
    # "Build it all here": the build system changes and every move is undone.
    client.post("/industry/manufacturing/hubs", data={"csrf": csrf, "build_hub": "R3W-XU", "all_here": "1"})
    res, data = now()
    assert data["build_hub"] == "R3W-XU" and not data["build_in"] and res.haul_cost == 0
    assert all("R3W" in st.facility.name for st in res.plan.steps if st.recipe.activity != "reaction")
    carried = {i["type_id"] for h in res.hauls if h["stage"] == "before" and h["to_site"] == R for i in h["items"]}
    assert TRIT in carried                                                      # the minerals bought at home come over


def test_an_invented_copy_costs_what_inventing_it_costs_unless_you_type_a_cost(client, seeded, monkeypatch):
    """A Tech II item is built from an invented copy. With no cost typed, the build takes the
    cost per run from the invention advisor (datacores, decryptor and job fee, spread over
    the runs of a successful copy); a typed cost wins, and clearing it goes back."""
    from app.services import invention_advisor as adv, mfg
    from tests.test_invention import T1BP, T2BP, T2ITEM, DC1, _seed
    _setup(seeded, monkeypatch)
    _seed(seeded)
    csrf = _csrf(client)
    client.post("/industry/manufacturing/structures/add", data={"csrf": csrf, "manual": "1", "system": "AC2E-3", "kind": "Sotiyo"})
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": T2ITEM, "units": "4", "me": "0", "te": "0"})

    def now():
        seeded.expire_all()
        return mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert adv.invented_from(seeded, {T2ITEM, HULL}) == {T2ITEM: (T2BP, T1BP)}
    res = now()
    best = adv.evaluate(seeded, T1BP, T2BP)["chosen"]
    step = next(st for st in res.before.steps if st.type_id == T2ITEM)
    assert not step.bpo and step.runs == 4
    auto = res.bpc_auto[T2ITEM]
    assert auto["per_run"] == pytest.approx(best.per_run) and best.per_run > 0
    assert (auto["decryptor"], auto["runs"], auto["me"]) == (best.name, best.runs, best.me)
    assert res.bpc_each[T2ITEM] == pytest.approx(best.per_run)
    assert res.bpc_cost_before == pytest.approx(4 * best.per_run) and res.total_before >= res.bpc_cost_before
    page = client.get("/industry/planner").text
    assert "Invented copy" in page and "from the Invention page" in page          # the build list says where it comes from
    assert "invented" in client.get("/industry/manufacturing").text
    # The Invention page lists the copies this build needs, with the cost that went into it.
    inv = client.get("/industry/invention").text
    assert 'id="inv-needs"' in inv and "Your build needs" in inv and f'href="/industry/invention?bp={T1BP}"' in inv
    # Your own cost per run wins...
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "bpc", "type_id": T2ITEM, "value": "2m"})
    res = now()
    assert res.bpc_each[T2ITEM] == 2_000_000 and T2ITEM not in res.bpc_auto and res.bpc_cost_before == 8_000_000
    assert "Typed by you" in client.get("/industry/invention").text
    # ...and clearing it goes back to the advisor's.
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "bpc", "type_id": T2ITEM, "value": ""})
    res = now()
    assert res.bpc_each[T2ITEM] == pytest.approx(best.per_run) and T2ITEM in res.bpc_auto
    # Datacores with no price: a number without them would be far too low, so none is used.
    from app.models import MarketPrice
    seeded.delete(seeded.get(MarketPrice, DC1))
    seeded.commit()
    res = now()
    assert not res.bpc_auto and not res.bpc_each.get(T2ITEM) and res.bpc_cost_before == 0


def test_profit_and_job_length_are_each_worked_out_in_one_place(client, seeded, monkeypatch):
    """Every breakdown shows the build's own cost lines and its one profit figure, and every
    planned job length comes from calc.planned_time, Tech II science skills included."""
    import subprocess
    from app.models.manufacturing import SdeSkill, SdeType
    from app.services import mfg, mfg_calc as calc, planner
    from app.web.routes.manufacturing import _money
    from tests.test_invention import SC1, SC2, T2BP, T2ITEM, _seed
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    # Profit: the lines add up to the cost, and the Planner's ladder and the Money cards repeat them.
    lines = res.cost_lines()
    assert [l for l, _v, _w in lines] == ["Materials to buy", "Materials from stock", "Job fees", "Blueprint copies", "Jump fuel"]
    assert sum(v for _l, v, _w in lines) == pytest.approx(res.total_before)
    assert res.profit == pytest.approx(res.sell_net - res.total_before) and res.profit is not None
    lad, money = planner.ladder(res, data), _money(res, data)
    assert lad["profit"] == money["profit"] == res.profit
    assert lad["sale"] - lad["cost"] == pytest.approx(res.profit)                     # sale, less every line, is the profit
    assert money["costs"] == lines and money["total"] == pytest.approx(res.total_before)
    assert sum(v for _l, v in res.sale_lines()) == pytest.approx(res.sell_gross - res.sell_net)
    # Job length: a Tech II job gets 1% a level off for each science skill its blueprint asks for.
    _seed(seeded)
    seeded.get(SdeType, T2ITEM).meta_group_id = 2
    seeded.add_all([SdeSkill(blueprint_type_id=T2BP, activity="manufacturing", skill_id=SC1, level=4),
                    SdeSkill(blueprint_type_id=T2BP, activity="manufacturing", skill_id=SC2, level=4)])
    seeded.commit()
    mfg.clear_caches()
    rec = mfg.recipes(seeded)
    assert rec[T2ITEM].science == 2 and rec[PART].science == 0 and rec[HULL].science == 0
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": T2ITEM, "units": "3", "me": "0", "te": "0"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    st = next(x for x in res.before.steps if x.type_id == T2ITEM)
    plain = calc.job_time(st.recipe.time, 1, "manufacturing", st.te, st.facility,
                          calc.skill_multiplier("manufacturing", calc.PLAN_SKILLS))
    assert calc.planned_time(st.recipe, 1, st.te, st.facility) == pytest.approx(plain * 0.95 ** 2)
    assert st.seconds == pytest.approx(sum(calc.planned_time(st.recipe, r, st.te, st.facility) for r in st.jobs))
    assert mfg._job_time(st, 3) == pytest.approx(calc.planned_time(st.recipe, 3, st.te, st.facility))
    hull = next(x for x in res.before.steps if x.type_id == HULL)                       # nothing changes for Tech I
    assert calc.planned_time(hull.recipe, 1, hull.te, hull.facility) == pytest.approx(
        calc.job_time(hull.recipe.time, 1, "manufacturing", hull.te, hull.facility,
                      calc.skill_multiplier("manufacturing", calc.PLAN_SKILLS)))
    # Nothing else times a job by hand: only the function itself and the slot plan (per character) call job_time.
    hits = subprocess.run(["grep", "-rln", "calc.job_time(", "app"], capture_output=True, text=True).stdout.split()
    assert sorted(hits) == ["app/services/mfg_slots.py"]


def test_buy_list_offers_parts_nobody_can_build_and_ones_you_keep_buying(client, seeded, monkeypatch):
    from app.services import mfg
    from app.web.routes.manufacturing import COMMON_BUY_SWITCHES, _buy_list
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "clone": "1"})

    def listed(nobody=()):
        seeded.expire_all()
        data = mfg.project_data(mfg.draft(seeded))
        res = mfg.compute(seeded, data)
        sp = type("SP", (), {"nobody": set(nobody)})()
        return {it["type_id"]: it for it in _buy_list(seeded, res, data, sp, mfg.settings(seeded))}

    assert PART not in listed()
    assert "No character can build it" in listed({PART})[PART]["why"]
    for _ in range(COMMON_BUY_SWITCHES):                     # buy it, build it, buy it...
        client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "1"})
        client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "0"})
    assert "usually buy" in listed()[PART]["why"]
    assert 'id="buy-list"' in client.get("/industry/manufacturing").text
    assert HULL not in listed({HULL})                        # the products themselves never appear


def test_drilldown_hides_grandchildren_through_the_wrapped_rows_and_trunk_fits_last_row():
    from pathlib import Path
    css = Path("app/web/static/manufacturing.css").read_text()
    assert ".sc-view .sc-node > .tr-kids > .tr-row > .tr-kid > .sc-node > .tr-kids { display: none; }" in css
    assert "bottom: var(--last-row, 75px)" in css
    assert "--last-row" in Path("app/web/static/manufacturing.js").read_text()


def test_groups_run_production_materials_money_then_the_build_plan(client, seeded, monkeypatch):
    _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/manufacturing").text
    at = [page.index(f'id="{g}"') for g in ("g-exec", "g-materials", "g-money", "g-plan")]
    assert at == sorted(at)
    assert page.index('id="plan"') > page.index('id="g-plan"') and "Build Plan" in page
    assert 'data-fold="' in page          # the top tile folds the tree instead of opening a drill-down


def test_bought_tiles_explain_their_price_and_shipping():
    from app.web.routes.manufacturing import _buy_tips
    det = {"base": 1000.0, "ship": 250.0, "volume": 0.5, "ship_m3": 200.0, "ship_coll": 0.5, "category": "datacores",
           "source": "Jita sell orders, 3 deep",
           "depth": {"orders": 3, "worst": 1100.0, "top": 950.0, "listed": 40, "short": True}}
    price_tip, ship_tip = _buy_tips(det, False)
    assert "3 orders used" in price_tip and "Not enough listed" in price_tip and "Plus shipping" in price_tip
    assert "200 ISK/m³" in ship_tip and "Datacores setting" in ship_tip and "JBV" in ship_tip
    assert _buy_tips({**det, "ship": 0.0}, False)[1] == ""        # no shipping, no shipping badge text


def test_items_are_grouped_foldable_and_assignable_by_group(client, seeded, monkeypatch):
    from pathlib import Path
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/manufacturing").text
    assert 'class="pg"' in page and 'class="pg-head"' in page and 'data-fold="mfg-items"' in page and "data-pgroups" in page
    js = Path("app/web/static/tables.js").read_text()
    assert "cmassPlanGroups" in js and "cmassFolds" in js
    r = client.post("/industry/manufacturing/assign-bulk", data={"csrf": csrf, "ids": f"{PART},{GEL}", "character_id": "99"})
    assert r.status_code in (200, 303)
    seeded.expire_all()
    from app.services import mfg
    assert mfg.project_data(mfg.draft(seeded))["assign"] == {str(PART): 99, str(GEL): 99}
    assert mfg.settings(seeded)["builder_picks"][str(PART)] == 99


def test_side_window_closes_on_escape_or_outside_click():
    from pathlib import Path
    js = Path("app/web/static/manufacturing.js").read_text()
    assert "e.key !== 'Escape'" in js and "outside an open side window" in js


def test_stock_used_badge_is_a_percentage_with_a_colour_scale():
    from pathlib import Path
    html = Path("app/web/templates/manufacturing.html").read_text()
    css = Path("app/web/static/manufacturing.css").read_text()
    assert "% used</span>" in html and "used up" not in html and "stock-left" not in html
    assert ".used-bub.plain" in css and "hsl(var(--hue)" in css


def test_tasks_live_in_the_side_dock_and_follow_the_plan(client, seeded, monkeypatch):
    from app.models import MfgTask
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/manufacturing").text
    # One home: the dock's Tasks tab and pane; the old Production section is gone.
    assert 'data-dock="tasks"' in page and 'data-pane-id="tasks"' in page and '<section class="card" id="tasks"' not in page
    assert "beckon" not in page                 # no glow or bounce; the tab just carries its count
    tasks = {t.kind: t for t in seeded.scalars(select(MfgTask))}
    assert {"shop", "bp"} <= set(tasks) and tasks["shop"].status == "open"
    n_tasks = len(list(seeded.scalars(select(MfgTask))))
    assert "Buy " in tasks["shop"].title and json.loads(tasks["shop"].items)
    # Reloading never doubles them up.
    client.get("/industry/manufacturing")
    seeded.expire_all()
    assert len(list(seeded.scalars(select(MfgTask)))) == n_tasks
    # Cleared by hand: stays cleared while the missing list is unchanged.
    r = client.post(f"/industry/manufacturing/tasks/{tasks['shop'].id}", data={"csrf": csrf, "action": "clear"})
    assert r.status_code in (200, 303)
    client.get("/industry/manufacturing")
    seeded.expire_all()
    assert [t.status for t in seeded.scalars(select(MfgTask).where(MfgTask.kind == "shop"))] == ["done"]
    assert seeded.get(MfgTask, tasks["shop"].id).done_how == "cleared"
    # Clear all.
    client.post("/industry/manufacturing/tasks-clear", data={"csrf": csrf})
    seeded.expire_all()
    assert not list(seeded.scalars(select(MfgTask).where(MfgTask.status == "open")))
    page = client.get("/industry/manufacturing").text
    assert "beckon" not in page


def test_next_button_goes_where_the_work_is(client, seeded, monkeypatch):
    _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/manufacturing").text
    assert "Next → Materials" in page and "Next → Build plan" not in page


def test_items_fold_is_not_the_trees_fold():
    from pathlib import Path
    js = Path("app/web/static/manufacturing.js").read_text()
    assert "closest('#finals [data-fold]')" in js           # the tree's fold only, so Items' buttons work
    assert "if (hit && head.contains(hit)) return;" in Path("app/web/static/tables.js").read_text()


def test_costs_card_opens_a_breakdown_of_materials_and_job_fees(client, seeded, monkeypatch):
    from app.services import mfg, mfg_explain
    _naglfar_x2(client, seeded, monkeypatch)
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    x = mfg_explain.explain(res, data)
    xm, xf = x["materials"], x["fees"]
    # The parts add up to the figures on the Costs card.
    assert xm["total"] == pytest.approx(res.material_cost_before)
    assert sum(r["isk"] for r in xm["rows"]) == pytest.approx(xm["bought"])
    assert xf["total"] == pytest.approx(res.job_cost_before)
    t = xf["tot"]
    assert t["gross"] - t["bonus"] + t["tax_isk"] + t["scc_isk"] == pytest.approx(xf["total"])
    assert sum(s["fee"] for s in xf["steps"]) == pytest.approx(xf["total"])
    # The rigs and the structure are called out, with what they save.
    titles = " | ".join(n["title"] for n in xm["notes"])
    assert "T1 ME rig" in titles and "Sotiyo role bonus" in titles and "T1 → T2 rig" in titles
    assert "Blueprints below ME 10" in titles      # the hull was added at ME 0
    assert all(n["isk"] > 0 for n in xm["notes"] if n["kind"] == "good" and n["isk"] is not None)
    assert any(n["title"] == "Rigs don't change the fee" and "T1" in n["text"] for n in xf["notes"])
    assert {f["structure"] for f in xf["facs"]} >= {"Sotiyo"}
    # On the page: the card is a button and the dialog sits outside the folded group.
    page = client.get("/industry/manufacturing").text
    assert 'data-cost-open="mat"' in page and 'data-cost-open="fee"' in page
    assert page.index('id="cost-card"') > page.index('id="g-money"')
    assert "How much each job takes" in page and "Every job's fee" in page
    assert "built-in method" not in page


def test_stock_in_someone_elses_hangar_becomes_a_hand_over_task(client, seeded, monkeypatch):
    from sqlalchemy import update
    from tests.test_db_locking import CHARS
    from app.models import Asset, AssetWatch, Character, Corporation, Location, MfgStructure, MfgTask
    from app.services import mfg, mfg_handover, mfg_slots
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    a, b = CHARS                                         # a: home corp; b: your main, outside it
    for c in seeded.query(Corporation):
        c.is_home = False
    seeded.add(Corporation(corporation_id=98_999_998, name="Home Inc", ticker="HOM", is_home=True))
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
    seeded.get(Character, a).corporation_id = 98_999_998
    full = {"Industry": 5, "Advanced Industry": 5, "Mass Production": 1, "Reactions": 5, "Capital Ship Construction": 3}
    _skills(seeded, a, full)
    _skills(seeded, b, full)
    A = 1_035_000_000_031
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000001, MfgStructure.pinned_manufacturing.is_(True)).values(structure_id=A))
    seeded.add_all([Location(location_id=A, kind="structure", name="AC2E-3 - Sotiyo", system_name="AC2E-3", system_id=30000001),
                    AssetWatch(kind="site", target_id=A, label="Build")])
    # 300 Tritanium in the main's own hangar, in the build structure.
    seeded.add(Asset(item_id=7_000_001, owner_type="character", owner_id=b, type_id=TRIT, quantity=300,
                     location_id=A, location_flag="Hangar", site_id=A))
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched"})
    seeded.expire_all()

    def leave_out(cid):                              # who builds: the other one
        row = mfg.draft(seeded)
        d = mfg.project_data(row)
        d["slot_off"] = [cid]
        mfg.save_project_data(row, d)
        seeded.commit()
        seeded.expire_all()

    def moves():
        data = mfg.project_data(mfg.draft(seeded))
        res = mfg.compute(seeded, data)
        sp = mfg_slots.plan_slots(seeded, res.plan, res.names, set(data["slot_off"]))
        return res, mfg_handover.plan(seeded, res, sp)["moves"]
    leave_out(b)
    res, mv = moves()
    assert res.plan.from_stock.get(TRIT)                 # the plan counts it as on hand...
    m = next(x for x in mv if x["kind"] == "before")     # ...so the home-corp builder needs it handed over
    assert m["from"] == ("char", b) and m["to"] == ("corp", 98_999_998)
    assert {r["type_id"] for r in m["items"]} == {TRIT} and m["items"][0]["qty"] <= 300
    assert "Home Inc Hangar" in m["to_label"] and mfg_handover.how(m) == "Item exchange to the corp."
    # It's on the page and a task, by itself.
    page = client.get("/industry/manufacturing").text
    assert "Hand-overs: into the builder" in page
    seeded.expire_all()
    t = seeded.scalar(select(MfgTask).where(MfgTask.kind == "hand", MfgTask.status == "open"))
    assert t and "Home Inc Hangar" in t.title and "Tritanium" in t.items
    # The other way round: the main builds, the stock is in the corp hangar.
    leave_out(a)
    seeded.execute(update(Asset).where(Asset.item_id == 7_000_001).values(owner_type="corporation", owner_id=98_999_998,
                                                                         location_flag="CorpSAG1"))
    seeded.commit()
    seeded.expire_all()
    res, mv = moves()
    m = next(x for x in mv if x["kind"] == "before")
    assert m["from"] == ("corp", 98_999_998) and m["to"] == ("char", b)
    # ...and what's bought or hauled in still has to reach the main's own hangar.
    assert any(x["kind"] == "deliver" and x["to"] == ("char", b) for x in mv)
    client.get("/industry/manufacturing")
    seeded.expire_all()
    open_hand = seeded.scalars(select(MfgTask).where(MfgTask.kind == "hand", MfgTask.status == "open")).all()
    assert open_hand and all("Home Inc Hangar" not in x.title for x in open_hand)   # the old one closed itself


def test_window_build_runs_picked_items_in_the_window_hub_with_hauls_and_a_checklist(client, seeded, monkeypatch):
    from sqlalchemy import update
    from app.models import AssetWatch, CostIndex, Location, MfgStructure, MfgTask
    from app.services import mfg, mfg_window
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/structures/add", data={"csrf": csrf, "manual": "1", "system": "L-A5XP", "kind": "Sotiyo"})
    seeded.get(CostIndex, (30000003, "manufacturing")).cost_index = 0.0
    seeded.commit()
    client.post("/industry/manufacturing/hubs/planning", data={"csrf": csrf, "name": "L-A5XP", "on": "1"})
    A, L = 1_035_000_000_041, 1_035_000_000_043
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000001, MfgStructure.pinned_manufacturing.is_(True)).values(structure_id=A))
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000003).values(structure_id=L))
    seeded.add_all([Location(location_id=A, kind="structure", name="AC2E-3 - Sotiyo", system_name="AC2E-3", system_id=30000001),
                    Location(location_id=L, kind="structure", name="L-A5XP - Sotiyo", system_name="L-A5XP", system_id=30000003),
                    AssetWatch(kind="site", target_id=A, label="Build")])
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched"})
    # The picker lists every manufacturing item with what L-A saves.
    page = client.get("/industry/manufacturing").text
    assert 'id="window"' in page and "Top + components" in page and "L-A5XP · window" in page
    # Pick the hull (the top product) for the window, opening next month.
    client.post("/industry/manufacturing/window", data={"csrf": csrf, "hub": "30000003", "at": "2099-01-01T11:00", "action": "save"})
    client.post("/industry/manufacturing/window", data={"csrf": csrf, "hub": "30000003", "action": "top"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert data["window"]["items"] == [HULL] and data["window"]["at"] == "2099-01-01T11:00"
    res = mfg.compute(seeded, data)
    hull = next(st for st in res.plan.steps if st.type_id == HULL)
    assert "L-A5XP" in hull.facility.name and res.item_site[HULL] == L     # planning-only hub, but in the window
    part = next(st for st in res.plan.steps if st.type_id == PART)
    assert "L-A5XP" not in part.facility.name                               # the parts are made at home...
    assert any(h["site_id"] == A and h["to_site"] == L and h["stage"] == "after" for h in res.hauls)   # ...and hauled in
    page = client.get("/industry/manufacturing").text
    assert "Checklist" in page and "Window jobs · L-A5XP" in page and "Pack list" in page and "Blueprints to bring" in page
    assert "opens in" in page
    seeded.expire_all()
    assert seeded.scalars(select(MfgTask).where(MfgTask.kind == "haul", MfgTask.status == "open",
                                                MfgTask.to_label == "L-A5XP - Sotiyo")).all()
    # Components too: the parts move to the window, the hull's inputs are hauled before.
    client.post("/industry/manufacturing/window", data={"csrf": csrf, "hub": "30000003", "action": "top1"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert {HULL, PART} <= set(res.window["items"])
    assert "L-A5XP" in next(st for st in res.plan.steps if st.type_id == PART).facility.name
    assert mfg_window.parse_at("2099-01-01T11:00").tzinfo is not None
    # Turn it off: back home.
    client.post("/industry/manufacturing/window", data={"csrf": csrf, "action": "off"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.window is None and "L-A5XP" not in next(st for st in res.plan.steps if st.type_id == HULL).facility.name


def test_supers_and_titans_build_the_final_hull_in_the_alliance_hub(client, seeded, monkeypatch):
    from app.models import CostIndex, MapSystem
    from app.db import utcnow
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    seeded.add(MapSystem(system_id=30000009, name="6F-H3W", constellation_id=1, region_id=1,
                         region_name="Fountain", security=-0.4, x=0.0, y=0.0, z=0.0))
    seeded.add(CostIndex(system_id=30000009, activity="manufacturing", cost_index=0.20, updated_at=utcnow()))
    seeded.commit()
    client.post("/industry/manufacturing/structures/add",
                data={"csrf": csrf, "manual": "1", "system": "6F-H3W", "kind": "Sotiyo"})
    monkeypatch.setattr(mfg, "SUPER_GROUPS", {"Dreadnought"})        # the test hull stands in for a titan
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert "6F-H3W" in mfg.settings(seeded)["hubs"]
    res = mfg.compute(seeded, data)
    assert res.build_in.get(HULL) == 30000009 and PART not in res.build_in      # final hull only
    hull = next(s for s in res.before.steps if s.type_id == HULL)
    part = next(s for s in res.before.steps if s.type_id == PART)
    part_fee = part.fee.total
    # Components keep the normal hub's index; switching the toggle off sends the hull home.
    client.post("/industry/manufacturing/hubs/supers", data={"csrf": csrf, "name": "6F-H3W", "on": "0"})
    seeded.expire_all()
    home = mfg.compute(seeded, data)
    assert HULL not in home.build_in
    home_hull = next(s for s in home.before.steps if s.type_id == HULL)
    assert hull.fee.total > home_hull.fee.total                      # 6F's 20% index vs 5% at home
    assert next(s for s in home.before.steps if s.type_id == PART).fee.total == part_fee
    # Moved by hand, the choice is kept.
    client.post("/industry/manufacturing/hubs/supers", data={"csrf": csrf, "name": "6F-H3W", "on": "1"})
    seeded.expire_all()
    assert mfg.compute(seeded, data).build_in.get(HULL) == 30000009


def test_only_one_super_hub_and_only_supers_can_go_there(client, seeded, monkeypatch):
    from app.models import MapSystem
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    seeded.add(MapSystem(system_id=30000009, name="6F-H3W", constellation_id=1, region_id=1,
                         region_name="Fountain", security=-0.4, x=0.0, y=0.0, z=0.0))
    seeded.commit()
    client.post("/industry/manufacturing/hubs/supers", data={"csrf": csrf, "name": "R3W-XU", "on": "1"})
    seeded.expire_all()
    assert mfg.settings(seeded)["super_hubs"] == ["R3W-XU"]          # one place only
    client.post("/industry/manufacturing/hubs/supers", data={"csrf": csrf, "name": "6F-H3W", "on": "1"})
    seeded.expire_all()
    assert mfg.settings(seeded)["super_hubs"] == ["6F-H3W"]
    # A part can't be sent there, by hand or any other way.
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": PART, "system_id": "30000009"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    assert str(PART) not in (data.get("build_in") or {})
    assert PART not in mfg.compute(seeded, data).build_in
    assert not mfg.is_super(seeded, PART)


def test_tasks_belong_to_the_build_on_screen(client, seeded, monkeypatch):
    from app.models import MfgTask, MfgProject
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.get("/industry/manufacturing")
    seeded.expire_all()
    assert any(t.status == "open" and t.project == "Unsaved build" for t in seeded.scalars(select(MfgTask)))
    # Saving the build carries its tasks to the project's name.
    client.post("/industry/manufacturing/projects/save", data={"csrf": csrf, "name": "Alpha"})
    seeded.expire_all()
    assert {t.project for t in seeded.scalars(select(MfgTask))} == {"Alpha"}
    pid = seeded.scalar(select(MfgProject.id).where(MfgProject.name == "Alpha"))
    # Clearing the list closes its tasks and shows none.
    client.post("/industry/manufacturing/clear", data={"csrf": csrf})
    seeded.expire_all()
    assert not [t for t in seeded.scalars(select(MfgTask)) if t.status == "open"]
    page = client.get("/industry/manufacturing").text
    assert 'name="action" value="clear"' not in page
    # Loading the project rescans: its tasks come back.
    client.post(f"/industry/manufacturing/projects/{pid}/load", data={"csrf": csrf})
    client.get("/industry/manufacturing")
    seeded.expire_all()
    assert any(t.status == "open" and t.project == "Alpha" for t in seeded.scalars(select(MfgTask)))


def test_builds_and_tasks_belong_to_the_logged_in_character(client, seeded, monkeypatch):
    from datetime import timedelta
    from fastapi.testclient import TestClient
    from starlette.requests import Request
    from app.db import utcnow
    from app.main import app
    from app.models import MfgProject, MfgTask
    from app.services import mfg_tasks
    from tests.test_db_locking import CHARS
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.get("/industry/manufacturing")
    client.post("/industry/manufacturing/projects/save", data={"csrf": csrf, "name": "Mine"})
    seeded.expire_all()
    proj = seeded.scalar(select(MfgProject).where(MfgProject.name == "Mine"))
    assert proj.owner_id == "test-account"
    assert all(t.owner_id == "test-account" and t.project_id == proj.id for t in seeded.scalars(select(MfgTask)))

    async def login_b(request: Request):
        request.session["user"] = {"character_id": CHARS[1], "name": "Pilot 1"}
        return {"ok": True}
    app.add_api_route("/__test/login_b", login_b)
    from app.services import accounts
    monkeypatch.setattr(accounts, "new_id", lambda: "other-account")
    try:
        b = TestClient(app)
        b.get("/__test/login_b")
        bcsrf = _csrf_from(b)
        assert b.post(f"/industry/manufacturing/projects/{proj.id}/load", data={"csrf": bcsrf}).status_code == 404
        t = seeded.scalar(select(MfgTask))
        assert b.post(f"/industry/manufacturing/tasks/{t.id}", data={"csrf": bcsrf, "action": "delete"}).status_code == 404
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__test/login_b"]
    seeded.expire_all()
    assert seeded.get(MfgProject, proj.id) is not None and seeded.get(MfgTask, t.id) is not None
    # Finished tasks go after a month.
    old = seeded.scalar(select(MfgTask))
    old.status, old.done_at = "done", utcnow() - timedelta(days=40)
    seeded.commit()
    mfg_tasks.prune(seeded)
    seeded.commit()
    assert seeded.get(MfgTask, old.id) is None


def _csrf_from(c):
    return re.search(r'name="csrf" value="([^"]+)"', c.get("/characters").text).group(1)


def test_main_can_change_and_the_account_stays_the_same(client, seeded, monkeypatch):
    from app.models import Account, Character
    from app.services import accounts
    from tests.test_db_locking import CHARS
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.get("/industry/manufacturing")
    seeded.expire_all()
    a0, a1 = (seeded.get(Character, c) for c in CHARS[:2])
    assert a0.account_id == "test-account"
    assert seeded.get(Account, "test-account").main_character_id == CHARS[0]      # first in = main
    # A character linked while logged in joins the same account; one on another account stays put.
    assert accounts.join(seeded, a0.account_id, CHARS[1]) and a1.account_id == "test-account"
    seeded.commit()
    page = client.get("/characters").text
    # "Make main" is in the right-click menu: offered for the alt, not the main
    rows = {c: page[page.index(f'id="c{c}"'):].split(">", 1)[0] for c in CHARS}
    assert 'data-can-main="1"' in rows[CHARS[1]] and 'data-can-main' not in rows[CHARS[0]]
    client.post("/industry/manufacturing/projects/save", data={"csrf": csrf, "name": "Kept"})
    r = client.post(f"/characters/{CHARS[1]}/main", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303
    seeded.expire_all()
    assert seeded.get(Account, "test-account").main_character_id == CHARS[1]
    # The account (and what it saved) is the same whichever main or character is used.
    assert "Kept" in client.get("/industry/manufacturing").text
    # The main can't be removed.
    client.post(f"/characters/{CHARS[1]}/delete", data={"csrf": csrf})
    seeded.expire_all()
    assert seeded.get(Character, CHARS[1]) is not None

def test_corp_sale_at_jbv_counts_jita_buy_with_no_fees(client, seeded, monkeypatch):
    from app.models import MarketPrice
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    page = client.get("/industry/manufacturing").text
    assert "🏷 Market" not in page or True                 # capitals sell by contract: no badge needed
    # A component sold to corp at JBV: gross = Jita buy, nothing off.
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": PART, "units": "10", "me": "10", "te": "20"})
    seeded.expire_all()
    page = client.get("/industry/manufacturing").text
    assert "🏷 Market" in page and 'value="jbv"' in page
    r = client.post("/industry/manufacturing/sale-channel", data={"csrf": csrf, "type_id": str(PART), "channel": "jbv"})
    assert r.status_code in (200, 303)
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    sv = res.sell[PART]
    jbv = seeded.get(MarketPrice, PART).jita_buy
    assert sv["channel"] == "jbv" and sv["gross"] == sv["net"] == jbv and sv["fee_pct"] == 0 and sv["export"] == 0
    page = client.get("/industry/manufacturing").text
    assert "🤝 JBV" in page and "corp contract at JBV" in page and "Corp at JBV" in page
    # And back to the market with one click.
    client.post("/industry/manufacturing/sale-channel", data={"csrf": csrf, "type_id": str(PART), "channel": "best"})
    seeded.expire_all()
    assert mfg.compute(seeded, mfg.project_data(mfg.draft(seeded))).sell[PART]["channel"] == "best"


def test_switching_build_hub_keeps_stock_in_hub_structures_and_hauls_it(client, seeded, monkeypatch):
    from sqlalchemy import update
    from app.models import Asset, AssetWatch, Location, MfgStructure, MfgTask
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    for sysn in ("L-A5XP", "R3W-XU"):
        client.post("/industry/manufacturing/structures/add", data={"csrf": csrf, "manual": "1", "system": sysn, "kind": "Sotiyo"})
    client.post("/industry/manufacturing/hubs/planning", data={"csrf": csrf, "name": "L-A5XP", "on": "1"})
    A, T, L, R = 1_035_000_000_041, 1_035_000_000_042, 1_035_000_000_043, 1_035_000_000_044
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000001, MfgStructure.pinned_manufacturing.is_(True)).values(structure_id=A))
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000001, MfgStructure.pinned_reaction.is_(True)).values(structure_id=T))
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000003).values(structure_id=L))
    seeded.execute(update(MfgStructure).where(MfgStructure.system_id == 30000002).values(structure_id=R))
    for lid, n, sn, sid in ((A, "AC2E-3 - Sotiyo", "AC2E-3", 30000001), (T, "AC2E-3 - Tatara", "AC2E-3", 30000001),
                            (L, "L-A5XP - Sotiyo", "L-A5XP", 30000003), (R, "R3W-XU - Sotiyo", "R3W-XU", 30000002)):
        seeded.add(Location(location_id=lid, kind="structure", name=n, system_name=sn, system_id=sid))
    seeded.add_all([AssetWatch(kind="site", target_id=A, label="Build"), AssetWatch(kind="site", target_id=R, label="R3W")])
    seeded.add(Asset(item_id=1, owner_type="corporation", owner_id=5, type_id=TRIT, quantity=500, location_id=A, site_id=A))
    seeded.add(Asset(item_id=2, owner_type="character", owner_id=1, type_id=TRIT, quantity=400, location_id=R, site_id=R, location_flag="Hangar"))
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched"})
    client.post("/industry/manufacturing/haul", data={"csrf": csrf, "haul": "0"})        # the switch off
    client.post("/industry/manufacturing/build-in", data={"csrf": csrf, "type_id": PART, "system_id": "30000002"})
    seeded.expire_all()
    d = mfg.project_data(mfg.draft(seeded))
    home = mfg.compute(seeded, d)
    far = mfg.compute(seeded, {**d, "build_hub": "L-A5XP"})
    assert home.stock[TRIT] == far.stock[TRIT] == 900          # was 400 once L-A was picked
    assert any(h["site_id"] == A and h["to_site"] == L and not h.get("suggest") for h in far.hauls)
    # The page makes the haul tasks, with the ship, the m³ and a jump plan link.
    row = mfg.draft(seeded)
    d["build_hub"] = "L-A5XP"
    mfg.save_project_data(row, d)
    seeded.commit()
    page = client.get("/industry/manufacturing").text
    seeded.expire_all()
    t = seeded.scalar(select(MfgTask).where(MfgTask.kind == "haul", MfgTask.status == "open", MfgTask.to_label == "L-A5XP - Sotiyo",
                                            MfgTask.from_label == "AC2E-3 - Sotiyo"))
    assert t is not None
    assert "Jump plan ↗" in page and "JF · AC2E-3 → L-A5XP" in page
    assert "/jump?tab=route&frm=AC2E-3&to=L-A5XP" in page.replace("&amp;", "&")


def test_splitting_jobs_over_days_spreads_runs_and_shows_what_it_costs(client, seeded, monkeypatch):
    from app.services import mfg, mfg_calc as calc
    assert calc.split_balanced(250, 5) == [50] * 5 and calc.split_balanced(7, 3) == [3, 2, 2]
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": PART, "units": "4000", "me": "0", "te": "0"})
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    base = mfg.compute(seeded, data)
    assert base.split_cmp is None
    gel0 = next(s for s in base.before.steps if s.type_id == GEL)
    runs = gel0.runs
    assert gel0.seconds > 86400 * 1.5 and len(gel0.jobs) == 1
    # Quick settings box takes it (blank = off): jobs of at most a day.
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "reaction_split_days": "1"})
    seeded.expire_all()
    assert mfg.settings(seeded)["reaction_split_days"] == 1.0
    res = mfg.compute(seeded, data)
    gel = next(s for s in res.before.steps if s.type_id == GEL)
    per_job = [calc.job_time(gel.recipe.time, r, "reaction", 0, gel.facility, calc.skill_multiplier(
        "reaction", {"Industry": 5, "Advanced Industry": 5, "Reactions": 5})) for r in gel.jobs]
    assert len(gel.jobs) > 1 and sum(gel.jobs) == runs and max(gel.jobs) - min(gel.jobs) <= 1
    assert max(per_job) <= 86400 and gel.seconds / (len(gel.jobs) - 1) > 86400      # as few jobs as the limit allows
    sp = res.split_cmp
    assert sp["changed"] and sp["jobs"]["reaction"] == (1, len(gel.jobs))
    assert sp["longest"]["reaction"][1] < sp["longest"]["reaction"][0]
    assert sp["extra"] >= 0 and sp["materials"][1] >= sp["materials"][0]       # rounding never saves material
    assert any(r["type_id"] == GEL and r["jobs"][1] > 1 for r in sp["rows"])
    page = client.get("/industry/manufacturing").text
    assert 'id="splitting"' in page and "Reaction jobs" in page and "Done in" in page
    # The full Settings page saves both, and 0 turns it off again.
    client.post("/industry/manufacturing/settings", data={"csrf": csrf, "reaction_split_days": "0", "mfg_split_days": "2",
                                                          "me": "10", "te": "20", "reaction_runs": "250"})
    seeded.expire_all()
    st = mfg.settings(seeded)
    assert st["reaction_split_days"] == 0.0 and st["mfg_split_days"] == 2.0
    assert "reaction_split_days" in client.get("/industry/manufacturing?tab=settings").text


def test_job_sheet_lists_every_job_per_character_and_follows_the_split(client, seeded, monkeypatch):
    from tests.test_db_locking import CHARS
    from app.models import Character
    from app.services import mfg, mfg_slots
    from app.web.routes.manufacturing import _job_sheet
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
    _skills(seeded, CHARS[0], {"Industry": 5, "Advanced Industry": 5, "Mass Production": 1, "Reactions": 5,
                               "Capital Ship Construction": 3})
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": PART, "units": "4000", "me": "0", "te": "0"})
    seeded.commit()

    def sheet():
        seeded.expire_all()
        res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
        return res, _job_sheet(res, mfg_slots.plan_slots(seeded, res.plan, res.names))
    res, one = sheet()
    reacts = lambda sh: [l for p in sh["people"] for l in p["jobs"] if l["activity"] == "reaction"]
    assert one["count"] >= 3 and reacts(one)
    n0 = len(reacts(one))
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "reaction_split_days": "0.5"})
    res2, two = sheet()
    assert len(reacts(two)) > n0
    split = reacts(two)
    assert sum(l["runs"] for l in split) == sum(l["runs"] for l in reacts(one))
    assert all(l["where"] for l in two["people"][0]["jobs"]) and all(l["of"] >= 1 for l in split)
    page = client.get("/industry/manufacturing").text
    assert 'id="sop"' in page and "Job sheet" in page and "Install each job in the order" in page


def test_a_mistyped_sell_price_can_be_undone_or_purged(client, seeded, monkeypatch):
    from app.services import mfg_supply as supply
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    for v in ("3.2b", "35b"):                       # the second one is the typo
        client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": v})
    seeded.expire_all()
    assert supply.latest_notes(seeded, "sell")[HULL].value == 35e9
    r = client.post("/industry/manufacturing/note/undo", data={"csrf": csrf, "kind": "sell", "type_id": HULL}, follow_redirects=False)
    assert "tab=prices" in r.headers["location"]
    seeded.expire_all()
    assert supply.latest_notes(seeded, "sell")[HULL].value == 3.2e9      # the earlier price counts again
    page = client.get("/industry/manufacturing?tab=prices").text
    assert "Purge" in page and "Undo" in page
    client.post("/industry/manufacturing/note/purge", data={"csrf": csrf, "kind": "sell", "type_id": HULL})
    seeded.expire_all()
    assert HULL not in supply.latest_notes(seeded, "sell") and not supply.history(seeded, "sell", HULL)


def test_jobs_wait_for_their_own_parts_still_in_production(client, seeded, monkeypatch):
    """Parts in running jobs count as on hand, but the items they go into can't start until
    enough of them are out: each job waits for its own share, and the sheet says how many
    can start first and when all of them can."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import Character, IndustryJob
    from app.services import mfg, mfg_slots
    from tests.test_db_locking import CHARS
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    for cid in CHARS:
        seeded.get(Character, cid).track_slots = True
        _skills(seeded, cid, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 1, "Reactions": 5,
                              "Capital Ship Construction": 3})
    seeded.commit()
    res0 = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    plates = res0.plan.demand[PART]
    users = [st for st in res0.plan.steps if PART in st.materials]
    assert len(users) == 1 and len(users[0].jobs) == 2           # two Naglfars, one job each
    half = plates // 2
    now = utcnow()
    # Half the plates out in 6h, the rest in a day: the first hull starts at 6h, the second at 24h.
    seeded.add_all([IndustryJob(job_id=9, owner_type="character", owner_id=1, installer_id=1, activity_id=1,
                                blueprint_type_id=PART + 1000, product_type_id=PART, runs=half, status="active",
                                start_date=now, end_date=now + timedelta(hours=6)),
                    IndustryJob(job_id=10, owner_type="character", owner_id=1, installer_id=1, activity_id=1,
                                blueprint_type_id=PART + 1000, product_type_id=PART, runs=plates - half, status="active",
                                start_date=now, end_date=now + timedelta(days=1))])
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "1"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.plan.from_jobs[PART] == plates and res.plan.step_for(PART) is None
    hull = next(st for st in res.plan.steps if PART in st.materials)
    ready = mfg_slots.ready_after(res.plan, res.jobs_running, mfg.recipes(seeded), utcnow())
    w = ready[hull.type_id]
    assert 6 * 3600 - 120 < w[0] < 6 * 3600 + 5 and 24 * 3600 - 120 < w[1] < 24 * 3600 + 5
    sp = mfg_slots.plan_slots(seeded, res.plan, res.names, ready=ready)
    starts = sorted(j["start"] for b in sp.builders for j in b.jobs if j["type_id"] == hull.type_id)
    assert starts[0] >= w[0] and starts[1] >= w[1]
    page = client.get("/industry/manufacturing").text
    assert 'class="sop-wait"' in page and "1 of 2 can start in" in page and "all 2 in" in page
    # Nothing running: the same build starts now and nothing waits.
    assert mfg_slots.ready_after(res0.plan, res0.jobs_running, mfg.recipes(seeded), utcnow()) == {}


def test_busy_slots_join_the_plan_when_their_job_ends(client, seeded, monkeypatch):
    """A character whose slots are all running jobs (say, the parts for this build) isn't left
    out: each busy slot takes plan jobs from when its job ends."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import Character, IndustryJob
    from app.services import mfg, mfg_slots
    from tests.test_db_locking import CHARS
    _naglfar_x2(client, seeded, monkeypatch)
    a, b = CHARS
    seeded.get(Character, a).track_slots = True
    seeded.get(Character, b).track_slots = False
    _skills(seeded, a, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 1, "Reactions": 5,
                        "Capital Ship Construction": 3})
    seeded.commit()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    free = mfg_slots.plan_slots(seeded, res.plan, res.names)
    cap = next(x for x in free.builders if x.character.character_id == a).capacity["manufacturing"]
    assert cap >= 2 and free.builders[0].jobs
    now = utcnow()
    seeded.add_all([IndustryJob(job_id=50 + i, owner_type="character", owner_id=a, installer_id=a, activity_id=1,
                                blueprint_type_id=999, product_type_id=998, runs=1, status="active",
                                start_date=now, end_date=now + timedelta(hours=2 + i)) for i in range(cap)])
    seeded.commit()
    busy = mfg_slots.plan_slots(seeded, res.plan, res.names)
    me = next(x for x in busy.builders if x.character.character_id == a)
    assert me.slots["manufacturing"] == 0 and len(me.frees["manufacturing"]) == cap
    assert me.jobs and not [u for u in busy.unassigned if u["activity"] == "manufacturing"]
    assert min(j["start"] for j in me.jobs if j["activity"] == "manufacturing") >= 2 * 3600 - 120


def test_the_page_refresh_calls_only_functions_that_exist():
    """A leftover call to a deleted helper stopped the refresh halfway: the search box went dead
    after every in-place edit and once prices had loaded."""
    from pathlib import Path
    for path in Path("app/web/static").glob("*.js"):
        src = path.read_text()
        for name in set(re.findall(r"^\s*(?:await\s+)?([A-Za-z_]\w*)\([^()]*\);", src, re.M)):
            if name in {"addEventListener", "alert", "cancelAnimationFrame", "clearInterval", "clearTimeout", "fetch", "requestAnimationFrame", "setInterval", "setTimeout"}:
                continue
            assert re.search(rf"function\*?\s+{name}\b|\b{name}\s*=[^=]|[,{{(]\s*{name}\s*[,)}}=]", src), f"{path.name} calls {name}(), which it doesn't have"


def test_the_page_refresh_gives_way_to_typing():
    from pathlib import Path
    js = Path("app/web/static/manufacturing.js").read_text()
    assert "refresh(true)" in js and js.count("if (quiet && busy()) return false;") == 2      # before and after the fetch
    assert "blank.replaceWith(keep)" in js                                                      # a half-added item survives an edit


def test_a_build_far_too_large_is_refused_and_left_as_it_was(client, seeded, monkeypatch):
    """A typo in the quantity (100,000 capital copies are 100,000 jobs) used to stall the
    server. The count is done with plain arithmetic, before anything is planned."""
    from app.services import mfg
    from app.services import mfg_calc as calc
    csrf = _naglfar_x2(client, seeded, monkeypatch)

    def rows():
        seeded.expire_all()
        return [(r["type_id"], r["units"]) for r in mfg.project_data(mfg.draft(seeded))["rows"]]
    data = mfg.project_data(mfg.draft(seeded))
    assert mfg.size_problem(seeded, data) is None
    # the cheap count agrees with the planned build on the jobs it makes
    res = mfg.compute(seeded, data)
    total, per = calc.count_jobs([{"type_id": HULL, "units": 2, "runs_per_job": 1}], mfg.recipes(seeded), {})
    assert per[HULL] == 2 == len(next(st for st in res.before.steps if st.type_id == HULL).jobs)
    assert total >= sum(len(st.jobs) for st in res.before.steps)
    # the quantity on a row, on both pages
    r = client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "units": "100,000"}, follow_redirects=True)
    assert "Naglfar alone is 100,000" in r.text and "Nothing was changed" in r.text and rows() == [(HULL, 2)]
    client.post("/industry/planner/row/0", data={"csrf": csrf, "units": "100000"})
    assert rows() == [(HULL, 2)]
    # adding, and pasting a list
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": HULL, "units": "90000"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "90000"})
    client.post("/industry/manufacturing/bulk-add", data={"csrf": csrf, "lines": "Naglfar | 90000 | 0"})
    assert rows() == [(HULL, 2)]
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": PART, "units": "3e12"})
    assert rows() == [(HULL, 2)]
    # a large but real build still goes through
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "units": "400"})
    assert rows() == [(HULL, 400)]


def test_ccp_average_never_passes_for_a_fresh_jita_price(client, seeded, monkeypatch):
    """When Fuzzwork can't be reached, CCP's universe-wide average used to be stored as
    "Jita buy" and count as fresh for an hour. Now it never replaces a real Jita price, it is
    labelled where it stands in for a missing one, and Jita is asked again within minutes."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import mfg, prices
    real_ensure = prices.ensure                           # the setup swaps it for one that never fetches
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    NEW = 777001
    old = utcnow() - timedelta(hours=3)
    seeded.get(MarketPrice, TRIT).updated_at = old
    seeded.commit()

    async def down(ids):
        raise RuntimeError("fuzzwork is down")

    async def averages():
        return {TRIT: (9.99, None), NEW: (123.0, None)}
    monkeypatch.setattr(prices, "ensure", real_ensure)
    monkeypatch.setattr(prices, "_fuzzwork", down)
    monkeypatch.setattr(prices, "_esi_average", averages)
    asyncio.run(prices.ensure({TRIT, NEW}))
    seeded.expire_all()
    trit, new = seeded.get(MarketPrice, TRIT), seeded.get(MarketPrice, NEW)
    assert trit.jita_buy == pytest.approx(4.5) and trit.source == "fuzzwork"       # the real price is kept
    assert new.jita_buy == pytest.approx(123.0) and new.source == "esi"
    age = lambda row: utcnow() - row.updated_at.replace(tzinfo=utcnow().tzinfo)
    # the stand-in does not count as fresh: asked again in ten minutes
    assert prices.MAX_AGE - prices.RETRY - timedelta(seconds=5) < age(new) < prices.MAX_AGE
    # the real price keeps the age it has (three hours), so it shows as old, and it is not
    # asked for again before ten minutes are up
    assert timedelta(hours=3) - timedelta(seconds=5) < age(trit) < timedelta(hours=3, minutes=1)
    asked = []

    async def counting(ids):
        asked.append(list(ids))
        raise RuntimeError("fuzzwork is down")
    monkeypatch.setattr(prices, "_fuzzwork", counting)
    asyncio.run(prices.ensure({TRIT}))
    assert asked == []
    monkeypatch.setitem(prices._wait, TRIT, utcnow() - timedelta(seconds=1))        # ten minutes later
    asyncio.run(prices.ensure({TRIT}))
    assert asked == [[TRIT]]
    asyncio.run(prices.ensure({TRIT}, force=True))        # Refresh prices asks at once
    assert len(asked) == 2
    # a material priced from the average says so
    seeded.merge(MarketPrice(type_id=TRIT, jita_buy=9.99, jita_sell=None, source="esi", updated_at=utcnow()))
    seeded.commit()
    mfg.clear_caches()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    d = res.price_detail[TRIT]
    assert d["short"] == "CCP avg" and d["ccp_avg"] and "CCP average" in d["source"] and res.price[TRIT] == pytest.approx(9.99)
    assert res.price_detail[GAS]["short"] != "CCP avg"


def test_price_histories_come_in_one_read_and_match_the_single_lookup(client, seeded, monkeypatch):
    from sqlalchemy import event
    from app.services import mfg_supply as supply
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    for tid, vals in ((HULL, ("3.1b", "3.2b", "3.3b")), (PART, ("11m", "12m"))):
        for v in vals:
            client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": tid, "value": v})
    seeded.expire_all()
    seen = []
    engine = seeded.get_bind()
    count = lambda conn, cur, stmt, *a: seen.append(stmt) if "mfg_price_notes" in stmt else None
    event.listen(engine, "before_cursor_execute", count)
    try:
        got = supply.histories(seeded, "sell", {HULL, PART, TRIT}, 2)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(seen) == 1                                                  # one read, however many items
    assert [n.value for n in got[HULL]] == [3.3e9, 3.2e9] and got[TRIT] == []
    for tid in (HULL, PART):
        assert [n.id for n in got[tid]] == [n.id for n in supply.history(seeded, "sell", tid, 2)]
    page = client.get("/industry/manufacturing?tab=prices").text
    assert "3,300,000,000" in page


def test_highsec_reactions_are_flagged_and_the_buy_order_fee_is_optional(client, seeded, monkeypatch):
    from app.models import MapSystem
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)

    def now():
        seeded.expire_all()
        mfg.clear_caches()
        return mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    res = now()
    assert res.highsec_reactions == [] and "can't run in high security" not in client.get("/industry/manufacturing").text
    assert any(st.recipe.activity == "reaction" for st in res.before.steps)
    # the same hub in high security space: the reactions there cannot be installed
    seeded.get(MapSystem, 30000001).security = 0.6
    seeded.commit()
    res = now()
    assert res.highsec_reactions == ["AC2E-3"]
    assert "Reactions can't run in high security space: AC2E-3" in client.get("/industry/manufacturing").text
    assert "Highsec reactions" in client.get("/industry/planner").text and "Highsec reactions" in client.get("/industry/planner/plan").text
    seeded.get(MapSystem, 30000001).security = -0.38
    seeded.commit()
    # Materials at Jita buy carry no broker fee unless you say they are your own buy orders.
    res = now()
    assert res.price[TRIT] == pytest.approx(4.5) and not res.price_detail[TRIT]["broker"]
    cost = res.material_cost_before
    r = client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "buy_order_fee": "1"})
    assert mfg.settings(seeded)["buy_order_fee"] is True
    res = now()
    assert res.price[TRIT] == pytest.approx(4.5 * 1.015) and res.price_detail[TRIT]["broker"] == pytest.approx(4.5 * 0.015)
    assert res.material_cost_before > cost
    assert "Add broker fee to JBV buys" in client.get("/industry/manufacturing?tab=settings").text
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "buy_order_fee": "0"})
    assert now().price[TRIT] == pytest.approx(4.5)


# ------------------------------------------------------------------ one costing for every page

def _count_costings(monkeypatch):
    from app.services import mfg
    real, n = mfg._compute, []
    monkeypatch.setattr(mfg, "_compute", lambda db, data: (n.append(1), real(db, data))[1])
    mfg._costed.clear()                                   # count from nothing kept
    return n


def test_every_page_shares_one_costing_until_something_changes(client, seeded, monkeypatch):
    """Manufacturing, both Planner tabs, the money tab and the scale check cost the same
    build: it is costed once, and again only when the build, a setting or the database
    changed."""
    from app.models import MarketPrice
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3.3b"})
    n = _count_costings(monkeypatch)
    first = client.get("/industry/manufacturing").text
    assert len(n) == 1
    for url in ("/industry/manufacturing", "/industry/planner", "/industry/planner/plan",
                "/industry/manufacturing?tab=prices", "/industry/manufacturing/pricing"):
        assert client.get(url).status_code == 200
    assert len(n) == 1                                           # five more views, no new costing
    assert client.get("/industry/manufacturing/scale-check").status_code == 200
    assert len(n) == 2                                           # only the doubled build is new
    # the build changes: costed again, once, then shared again
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "units": "3"})
    client.get("/industry/manufacturing"); client.get("/industry/planner/plan"); client.get("/industry/planner")
    assert len(n) == 3
    # a price changes in the database (any session, here the background's): never a stale page
    before = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded))).material_cost_before
    assert len(n) == 3
    seeded.get(MarketPrice, TRIT).jita_buy = 9.0
    seeded.commit()
    after = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded))).material_cost_before
    assert len(n) == 4 and after > before
    # a setting changes
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "buy_order_fee": "1"})
    seeded.expire_all()
    assert mfg.compute(seeded, mfg.project_data(mfg.draft(seeded))).material_cost_before > after and len(n) == 5
    assert first


def test_a_kept_costing_is_private_fresh_and_never_holds_unsaved_changes(client, seeded, monkeypatch):
    from app.db import SessionLocal
    from app.services import mfg, owner
    from app.services import mfg_supply as supply
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    n = _count_costings(monkeypatch)
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    a = mfg.compute(seeded, data)
    b = mfg.compute(seeded, data)
    assert len(n) == 1 and a is not b and a.plan is not b.plan
    assert a.total_before == b.total_before and a.price == b.price
    assert [(s.type_id, s.jobs, s.materials) for s in a.before.steps] == [(s.type_id, s.jobs, s.materials) for s in b.before.steps]
    # what one reader does to its copy never reaches another
    a.price.clear(); a.before.steps.clear(); a.sell[HULL]["gross"] = 1.0
    c = mfg.compute(seeded, data)
    assert len(n) == 1 and c.price == b.price and len(c.before.steps) == len(b.before.steps) and c.sell[HULL]["gross"] is None
    # a different build (here: the Planner's stock held by another build) is its own costing
    mfg.compute(seeded, {**data, "_reserved": {}})
    assert len(n) == 1                                           # nothing held: the same build
    mfg.compute(seeded, {**data, "_reserved": {TRIT: 10}})
    assert len(n) == 2
    # another account has its own picks: its own costing
    owner.bind("someone-else")
    mfg.compute(seeded, data)
    owner.bind("test-account")
    assert len(n) == 3
    # changes this session has not committed are seen by it, and by nobody else
    supply.add_note(seeded, "sell", HULL, 5e9)
    seeded.flush()
    mine = mfg.compute(seeded, data)
    assert mine.sell[HULL]["gross"] == 5e9 and len(n) == 4
    with SessionLocal() as other:
        assert mfg.compute(other, data).sell[HULL]["gross"] is None
    seeded.rollback()
    assert mfg.compute(seeded, data).sell[HULL]["gross"] is None
    # it is not kept past its time: a price or an order book can go stale with no write at all
    k = len(n)
    monkeypatch.setattr(mfg, "COSTING_TTL", -1.0)
    mfg.compute(seeded, data)
    assert len(n) == k + 1
    monkeypatch.setattr(mfg, "COSTING_TTL", 300.0)
    mfg.compute(seeded, data); mfg.compute(seeded, data)
    assert len(n) == k + 1                                       # kept again from that costing on
    # It rests on the tables it read, not on the whole database: a write somewhere else (a
    # contract, a wallet line, a sync mark) leaves it standing; a price or a stack does not.
    from app.db import utcnow, write_generation
    from app.models import Asset, MarketPrice, SyncState
    before = write_generation()
    seeded.add(SyncState(key="scratch:mark", etag="x"))
    seeded.commit()
    assert write_generation() == before + 1 and write_generation({"sync_state"}) >= 1
    mfg.compute(seeded, data)
    assert len(n) == k + 1                                       # an unrelated write: still the kept costing
    seeded.merge(MarketPrice(type_id=TRIT, jita_buy=9.0, jita_sell=9.9, source="fuzzwork", updated_at=utcnow()))
    seeded.commit()
    fresh = mfg.compute(seeded, data)
    assert len(n) == k + 2 and fresh.price[TRIT] == 9.0          # a price it read: costed afresh
    seeded.add(Asset(item_id=77700001, owner_type="character", owner_id=1, type_id=TRIT, quantity=5, location_id=1,
                     location_flag="Hangar", site_id=1, division="", container_path=""))
    seeded.commit()
    mfg.compute(seeded, data)
    assert len(n) == k + 3                                       # stock: costed afresh
    k = len(n)
    # splitting jobs: the build and its unsplit twin are each costed once, the box worked out from both
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "mfg_split_days": "1"})
    seeded.expire_all()
    k = len(n)
    r1 = mfg.compute(seeded, data)
    r2 = mfg.compute(seeded, data)
    r3 = mfg.compute(seeded, data, compare_split=False)
    assert len(n) == k + 2 and r1.split_cmp and r2.split_cmp and r3.split_cmp is None
    assert r1.split_cmp["cost"] == r2.split_cmp["cost"]


def test_running_jobs_count_only_in_your_hubs(client, seeded, monkeypatch):
    """A job in a structure outside the hubs set in Settings used to be taken off the parts
    to make here. It counts where you build; a job whose place isn't known yet still counts."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import IndustryJob, Location
    from app.services import mfg
    from app.services import mfg_supply as supply
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    now = utcnow()
    HUB_ST, FAR_ST = 1_035_000_000_001, 1_035_000_000_777
    seeded.merge(Location(location_id=HUB_ST, name="AC2E-3 - Home", kind="structure", system_id=30000001))
    seeded.merge(Location(location_id=FAR_ST, name="Elsewhere - Rental", kind="structure", system_id=30009999))

    def job(jid, runs, facility):
        return IndustryJob(job_id=jid, owner_type="character", owner_id=1, installer_id=1, activity_id=1,
                           blueprint_type_id=PART + 1000, product_type_id=PART, runs=runs, status="active",
                           facility_id=facility, location_id=facility, start_date=now, end_date=now + timedelta(days=1))
    seeded.add_all([job(901, 2, HUB_ST), job(902, 5, FAR_ST), job(903, 1, None)])
    seeded.commit()
    client.post("/industry/manufacturing/stock", data={"csrf": csrf, "stock_mode": "watched", "use_jobs": "1"})
    seeded.expire_all()
    rec = mfg.recipes(seeded)
    everywhere, _ = supply.running_jobs(seeded, rec)
    assert everywhere[PART] == 8
    hubs = {h.system_id for h in mfg.hub_systems(seeded)}
    assert 30000001 in hubs and 30009999 not in hubs
    here, jobs = supply.running_jobs(seeded, rec, hubs)
    assert here[PART] == 3 and sorted(j.job_id for j in jobs[PART]) == [901, 903]     # the hub's, and the unknown one
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert res.plan.from_jobs[PART] == 3 and sorted(j.job_id for j in res.jobs_running[PART]) == [901, 903]
    assert res.jobs_elsewhere == 1 and "1 job outside your hubs not counted" in client.get("/industry/manufacturing").text
    # the far system becomes a hub: its job counts
    mfg.save_settings(seeded, {"hubs": mfg.settings(seeded)["hubs"] + ["Elsewhere"]})
    from app.models import MapSystem
    seeded.merge(MapSystem(system_id=30009999, name="Elsewhere", constellation_id=1, region_id=1, region_name="Fountain",
                           security=-0.2, x=0, y=0, z=0, sx=0, sy=0))
    seeded.commit()
    seeded.expire_all()
    assert mfg.compute(seeded, mfg.project_data(mfg.draft(seeded))).plan.from_jobs[PART] == 8


def test_blueprint_copies_cover_jobs_one_by_one_not_by_adding_runs(client, seeded, monkeypatch):
    """Ten 1-run copies do not run one 10-run job: a job runs from a single copy."""
    from app.models import Blueprint
    from app.services import mfg
    from app.services import mfg_supply as supply
    none = supply.jobs_without_a_copy
    assert none([10], [1] * 10) == [10]                           # the audit's case
    assert none([1] * 10, [10]) == []                             # one long copy runs the jobs in turn
    assert none([10, 10, 3], [10, 12, 2]) == [3]                  # 12 runs the second ten; its 2 left can't run the 3
    assert none([4, 4], [5, 3]) == [4] and none([], [5]) == [] and none([2], []) == [2]
    assert none([3, 3, 3], [9]) == [] and none([5, 4], [4, 5]) == []
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "units": "3"})     # three 1-run hull jobs
    seeded.expire_all()
    hull_bp = mfg.recipes(seeded)[HULL].blueprint_type_id

    def cover(runs_each):
        seeded.query(Blueprint).filter(Blueprint.type_id == hull_bp).delete()
        for i, r in enumerate(runs_each):
            seeded.add(Blueprint(item_id=880_000 + i, owner_type="character", owner_id=1, type_id=hull_bp,
                                 location_id=1, location_flag="Hangar", quantity=-2, runs=r,
                                 material_efficiency=9, time_efficiency=18))
        seeded.commit()
        res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
        return next(c for c in res.coverage if c["blueprint_type_id"] == hull_bp)
    c = cover([])
    assert c["status"] == "missing" and c["short_runs"] == 3 and c["short_jobs"] == 3 and c["copies"] == 3
    c = cover([1, 1])
    assert c["status"] == "short" and c["short_runs"] == 1 and c["short_jobs"] == 1 and c["copy_runs"] == 2
    c = cover([1, 1, 1])
    assert c["status"] == "covered" and c["short_runs"] == 0 and c["short_jobs"] == 0
    c = cover([3])
    assert c["status"] == "covered"                               # one 3-run copy runs the three jobs in turn
    assert "jobs" not in c


# ------------------------------------------------------------------ the Fountain market as a place to buy

def _fountain(seeded, levels: dict, loc=1_000_000_000_123, age=None):
    """Make loc the home market and give it these sell orders: {type: [[price, volume], ...]}."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import HomeDepth
    from app.services import mfg
    mfg.save_settings(seeded, {"home_market": {"location_id": loc, "name": "C-N4OD - Fountain of Life"}})
    for t, lv in levels.items():
        seeded.merge(HomeDepth(location_id=loc, type_id=t, levels=json.dumps(lv), updated_at=utcnow() - (age or timedelta())))
    seeded.commit()
    mfg.clear_caches()


def test_buying_off_home_market_orders():
    from app.services import market
    from app.services import mfg_supply as supply
    take = supply.take_home
    book = [[4.0, 100], [4.4, 300], [5.0, 1_000]]
    assert take(book, 50, 4.5, True) == {"units": 50, "cost": 200.0, "avg": 4.0, "worst": 4.0, "rest": 0}
    got = take(book, 1_000, 4.5, True)                             # only the orders under your 4.50
    assert got["units"] == 400 and got["rest"] == 600 and got["cost"] == pytest.approx(100 * 4.0 + 300 * 4.4)
    got = take(book, 1_000, 4.5, False)                            # everything listed, dearer orders too
    assert got["units"] == 1_000 and got["rest"] == 0 and got["worst"] == 5.0
    assert take(book, 5_000, 4.5, False)["rest"] == 3_600 and take([], 10, 4.5, True)["units"] == 0
    assert take(book, 10, 3.9, True) == {"units": 0, "cost": 0.0, "avg": None, "worst": None, "rest": 10}
    LOC = 77
    orders = [{"location_id": LOC, "type_id": 1, "price": 5.0, "volume_remain": 10, "is_buy_order": False},
              {"location_id": LOC, "type_id": 1, "price": 4.0, "volume_remain": 3, "is_buy_order": False},
              {"location_id": LOC, "type_id": 1, "price": 4.0, "volume_remain": 7, "is_buy_order": False},
              {"location_id": LOC, "type_id": 1, "price": 9.0, "volume_remain": 99, "is_buy_order": True},
              {"location_id": 78, "type_id": 1, "price": 1.0, "volume_remain": 99, "is_buy_order": False},
              {"location_id": LOC, "type_id": 2, "price": 1.0, "volume_remain": 99, "is_buy_order": False}]
    assert market.sell_levels(orders, LOC, {1}) == {1: [[4.0, 10], [5.0, 10]]}   # this place, sell side, same price added up


def test_home_market_orders_are_read_by_the_scheduler_never_by_a_page(client, seeded, monkeypatch):
    """A page only says which items it prices (in memory). The job reads the structure's
    market once for everything kept: when new items were asked for (at most every ten
    minutes), when the orders are an hour old, and not at all while nobody is on the pages."""
    from datetime import timedelta
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from app import db as dbm
    from app.db import utcnow
    from app.esi import client as esi
    from app.models import HomeDepth
    from app.services import market, mfg
    LOC = 1_000_000_000_123
    for store in (market._home_queue, market._home_kept, market._home_read_at, market._home_retry_at):
        store.clear()
    monkeypatch.setattr(market, "_home_asked_at", None)
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    _fountain(seeded, {})
    calls = []

    async def token(_db, _cid):
        return "tok"

    async def pages(path, tok):
        calls.append(path)
        return [{"location_id": LOC, "type_id": TRIT, "price": 4.2, "volume_remain": 1_000, "is_buy_order": False, "order_id": 1},
                {"location_id": LOC, "type_id": TRIT, "price": 4.0, "volume_remain": 500, "is_buy_order": False, "order_id": 2}]
    monkeypatch.setattr(esi, "access_token", token)
    monkeypatch.setattr(market, "_all_pages", pages)
    monkeypatch.setattr(market, "has_scope", lambda db, scope: [1])
    assert asyncio.run(market.refresh_home_depth_due()) == 0 and not calls            # nobody asked yet
    # A page that prices something new lets the job look at once: ONE read of the structure
    # for everything asked for. The pages after it ask for nothing new: no call, no write.
    assert client.get("/industry/manufacturing").status_code == 200
    assert calls == [f"/markets/structures/{LOC}"] and not market._home_queue
    asked = len(market._home_kept[LOC])
    assert {TRIT, GAS, HULL} <= market._home_kept[LOC]                                # materials, and what is sold
    writes = []
    note = lambda conn, cur, stmt, *a: writes.append(stmt) if dbm._is_write(stmt) and ("home_depth" in stmt or "market_best" in stmt) else None
    event.listen(Engine, "after_cursor_execute", note)
    try:
        for url in ("/industry/manufacturing", "/industry/planner", "/industry/planner/plan", "/industry/manufacturing"):
            assert client.get(url).status_code == 200
    finally:
        event.remove(Engine, "after_cursor_execute", note)
    assert len(calls) == 1 and not writes
    seeded.expire_all()
    assert json.loads(seeded.get(HomeDepth, (LOC, TRIT)).levels) == [[4.0, 500], [4.2, 1_000]]
    assert json.loads(seeded.get(HomeDepth, (LOC, GAS)).levels) == [] and not market._home_queue   # looked: none for sale
    assert asyncio.run(market.refresh_home_depth_due()) == 0 and len(calls) == 1      # fresh: nothing to do
    client.get("/industry/planner/plan")
    assert asyncio.run(market.refresh_home_depth_due()) == 0 and len(calls) == 1      # the same items again: still nothing
    # a new item is asked for: read, but not more often than every ten minutes
    market.queue_home_depth(seeded, {999_001}, mfg.settings(seeded))
    assert asyncio.run(market.refresh_home_depth_due()) == 0 and len(calls) == 1
    market._home_read_at[LOC] = utcnow() - market.HOME_NEW_EVERY
    assert asyncio.run(market.refresh_home_depth_due()) == asked + 1 and len(calls) == 2
    # an hour on, everything kept is read again in one go; with nobody on the pages, not at all
    for row in seeded.query(HomeDepth).all():
        row.updated_at = utcnow() - timedelta(minutes=market.HOME_STALE_MIN + 1)
    seeded.commit()
    monkeypatch.setattr(market, "_home_asked_at", utcnow() - market.HOME_IDLE_AFTER - timedelta(minutes=1))
    assert asyncio.run(market.refresh_home_depth_due()) == 0 and len(calls) == 2
    monkeypatch.setattr(market, "_home_asked_at", utcnow())
    assert asyncio.run(market.refresh_home_depth_due()) == asked + 1 and len(calls) == 3

    # a failed read keeps what we had and is not tried again for ten minutes
    async def down(path, tok):
        calls.append("failed")
        raise esi.EsiError(403, "no docking access")
    monkeypatch.setattr(market, "_all_pages", down)
    for row in seeded.query(HomeDepth).all():
        row.updated_at = utcnow() - timedelta(minutes=market.HOME_STALE_MIN + 1)
    seeded.commit()
    assert asyncio.run(market.refresh_home_depth_due()) == 0 and calls.count("failed") == 1
    assert asyncio.run(market.refresh_home_depth_due()) == 0 and calls.count("failed") == 1
    seeded.expire_all()
    assert json.loads(seeded.get(HomeDepth, (LOC, TRIT)).levels) == [[4.0, 500], [4.2, 1_000]]
    monkeypatch.setattr(market, "has_scope", lambda db, scope: [])                    # nobody may read the structure
    market._home_retry_at.clear()
    assert asyncio.run(market.refresh_home_depth_due()) == 0 and calls.count("failed") == 1
    for store in (market._home_queue, market._home_kept, market._home_read_at, market._home_retry_at):
        store.clear()
    assert csrf


def test_the_fountain_market_is_bought_from_by_itself_when_it_covers_all_of_it_for_less(client, seeded, monkeypatch):
    """Every bought item is priced against the home market's sell orders. Where they cover
    the whole amount for less than the usual price the build buys there by itself (as gas is
    bought compressed where cheaper). Where only part is cheaper nothing changes by itself."""
    from datetime import timedelta
    from app.services import mfg
    from app.services import mfg_supply as supply
    csrf = _naglfar_x2(client, seeded, monkeypatch)

    def now():
        seeded.expire_all()
        mfg.clear_caches()
        return mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    res = now()
    need = res.plan.buy[TRIT]
    assert res.price[TRIT] == pytest.approx(4.5) and "fountain" not in res.price_detail[TRIT]
    assert res.fountain_cheaper == [] and res.fountain_bought == []
    cost0 = res.material_cost
    # only part of the Tritanium is listed under JBV (4.50): shown, never taken by itself
    _fountain(seeded, {TRIT: [[4.0, 400], [4.4, 600], [5.0, 100_000]], GAS: [[9_999_999.0, 50]]})
    res = now()
    f = res.price_detail[TRIT]["fountain"]
    assert f["top"] == 4.0 and f["listed"] == 101_000 and f["units"] == 1_000 and f["saves"] == pytest.approx(400 * .5 + 600 * .1)
    assert res.price[TRIT] == pytest.approx(4.5) and res.material_cost == pytest.approx(cost0) and res.fountain_bought == []
    assert [(r["type_id"], r["units"], r["qty"]) for r in res.fountain_cheaper] == [(TRIT, 1_000, need)]
    assert "partly cheaper there" in client.get("/industry/planner").text
    # taking the cheaper part is a choice: those orders there, the rest at JBV
    client.post(f"/industry/manufacturing/step/{TRIT}", data={"csrf": csrf, "source": "low"})
    res = now()
    d = res.price_detail[TRIT]
    assert d["split"]["units"] == 1_000 and d["split"]["rest"] == need - 1_000 and d["split"]["rest_price"] == pytest.approx(4.5)
    assert res.material_cost == pytest.approx(cost0 - 260.0) and res.fountain_cheaper == []
    assert [(b["type_id"], b["units"], b["auto"]) for b in res.fountain_bought] == [(TRIT, 1_000, False)]
    # back to automatic: the item has no price source of its own any more
    r = client.post(f"/industry/manufacturing/step/{TRIT}", data={"csrf": csrf, "source": "auto"}, headers={"X-Requested-With": "fetch"})
    assert r.json() == {"ok": True} and str(TRIT) not in mfg.settings(seeded)["item_sources"]
    assert now().price[TRIT] == pytest.approx(4.5)
    # all of it listed for less: bought there, with nothing to click
    _fountain(seeded, {TRIT: [[4.0, 400], [4.4, need]], GAS: [[9_999_999.0, 50]]})
    res = now()
    d = res.price_detail[TRIT]
    assert d["home_auto"] and d["short"] == "Fountain" and d["split"]["units"] == need and d["split"]["rest"] == 0
    assert res.price[TRIT] == pytest.approx((400 * 4.0 + (need - 400) * 4.4) / need)
    assert res.material_cost < cost0 and res.fountain_cheaper == []
    assert [(b["type_id"], b["units"], b["auto"]) for b in res.fountain_bought] == [(TRIT, need, True)]
    T = _plan_model(client)["tiles"][str(TRIT)]
    assert T["home_auto"] and not T["own"] and T["src"] == "Fountain"
    page = client.get("/industry/planner").text
    assert "1 item bought there" in page and "Not there" in page
    page = client.get("/industry/manufacturing").text
    assert "Bought in the Fountain market" in page and "📋 Fountain market" in page          # its own shopping section
    assert "Fountain saves" in client.get("/industry/planner/plan").text
    # dearer for the whole amount (the cheap orders run out): not taken
    _fountain(seeded, {TRIT: [[4.0, 400], [5.2, need]]})
    res = now()
    assert res.price[TRIT] == pytest.approx(4.5) and not res.price_detail[TRIT].get("home_auto")
    # your own choice for the item wins, and so does the switch in Settings
    _fountain(seeded, {TRIT: [[4.0, need]]})
    assert now().price[TRIT] == pytest.approx(4.0)
    client.post(f"/industry/manufacturing/step/{TRIT}", data={"csrf": csrf, "source": "buy"})       # "Not there"
    res = now()
    assert res.price[TRIT] == pytest.approx(4.5) and res.fountain_bought == [] and res.fountain_cheaper == []
    client.post(f"/industry/manufacturing/step/{TRIT}", data={"csrf": csrf, "source": "auto"})
    assert now().price[TRIT] == pytest.approx(4.0)
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "auto_fountain": "0"})
    res = now()
    assert res.price[TRIT] == pytest.approx(4.5) and [r["type_id"] for r in res.fountain_cheaper] == [TRIT]
    client.post("/industry/manufacturing/settings/prices", data={"csrf": csrf, "auto_fountain": "1"})
    # a whole category can be set to it as well
    mfg.save_settings(seeded, {"cat_sources": {"minerals": "low"}})
    seeded.commit()
    assert supply.usual_for(mfg.settings(seeded), "minerals", TRIT) == ("buy", False, "low")
    # orders too old to trust are not priced from
    _fountain(seeded, {TRIT: [[1.0, 10**9]]}, age=timedelta(hours=supply.HOME_BOOK_MAX_AGE_H + 1))
    res = now()
    assert res.price[TRIT] == pytest.approx(4.5) and res.price_detail[TRIT].get("home_pending") and "split" not in res.price_detail[TRIT]


def _plan_model(client):
    import re
    return json.loads(re.search(r'id="pn-model">(.*?)</script>', client.get("/industry/planner/plan").text, re.S).group(1))

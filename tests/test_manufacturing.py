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

LY = 9_460_730_472_580_800
# Type ids used in the fake static data.
TRIT, PYE, PART, HULL, GEL, GAS, SOT, TAT, ACC = 34, 35, 3001, 2001, 4001, 16634, 35827, 35836, 34201


def _sde_zip():
    def jl(rows):
        return "\n".join(json.dumps(r) for r in rows)
    cats = [{"_key": 4, "name": {"en": "Material"}}, {"_key": 6, "name": {"en": "Ship"}},
            {"_key": 17, "name": {"en": "Commodity"}}, {"_key": 9, "name": {"en": "Blueprint"}},
            {"_key": 65, "name": {"en": "Structure"}}, {"_key": 35, "name": {"en": "Decryptors"}}]
    groups = [{"_key": 18, "name": {"en": "Mineral"}, "categoryID": 4},
              {"_key": 485, "name": {"en": "Dreadnought"}, "categoryID": 6},
              {"_key": 873, "name": {"en": "Capital Construction Components"}, "categoryID": 17},
              {"_key": 429, "name": {"en": "Composite"}, "categoryID": 4},
              {"_key": 711, "name": {"en": "Gas Isotopes"}, "categoryID": 4},
              {"_key": 105, "name": {"en": "Dreadnought Blueprint"}, "categoryID": 9},
              {"_key": 1888, "name": {"en": "Composite Reaction Formulas"}, "categoryID": 24},
              {"_key": 1404, "name": {"en": "Engineering Complex"}, "categoryID": 65},
              {"_key": 1406, "name": {"en": "Refinery"}, "categoryID": 65},
              {"_key": 1304, "name": {"en": "Decryptors"}, "categoryID": 35}]
    t = lambda k, n, g, **kw: dict({"_key": k, "name": {"en": n}, "groupID": g, "published": True,
                                    "portionSize": 1, "volume": 1.0}, **kw)
    types = [t(TRIT, "Tritanium", 18, volume=0.01), t(PYE, "Pyerite", 18, volume=0.01),
             t(PART, "Capital Armor Plates", 873, volume=10), t(HULL, "Naglfar", 485, volume=15_000_000),
             t(GEL, "Titanium Carbide", 429), t(GAS, "Atmospheric Gases", 711),
             t(9001, "Naglfar Blueprint", 105), t(9002, "Capital Armor Plates Blueprint", 105),
             t(9003, "Titanium Carbide Reaction Formula", 1888),
             t(SOT, "Sotiyo", 1404), t(TAT, "Tatara", 1406), t(ACC, "Accelerant Decryptor", 1304)]
    bps = [{"_key": 9001, "maxProductionLimit": 1, "activities": {"manufacturing": {
                "time": 3600, "materials": [{"typeID": PART, "quantity": 10}, {"typeID": TRIT, "quantity": 1000}],
                "products": [{"typeID": HULL, "quantity": 1}]}}},
           {"_key": 9002, "maxProductionLimit": 40, "activities": {"manufacturing": {
                "time": 600, "materials": [{"typeID": TRIT, "quantity": 50}, {"typeID": GEL, "quantity": 2}],
                "products": [{"typeID": PART, "quantity": 1}]}}},
           {"_key": 9003, "maxProductionLimit": 1, "activities": {"reaction": {
                "time": 10800, "materials": [{"typeID": GAS, "quantity": 100}],
                "products": [{"typeID": GEL, "quantity": 200}]}}}]
    dogma = [{"_key": ACC, "dogmaAttributes": [{"attributeID": 1112, "value": 1.2},
             {"attributeID": 1113, "value": 2}, {"attributeID": 1114, "value": 10}, {"attributeID": 1124, "value": 1}]}]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, rows in (("categories", cats), ("groups", groups), ("types", types),
                           ("blueprints", bps), ("typeDogma", dogma)):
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
    assert out["blueprints"] == 3 and out["decryptors"] == 1, out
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
    for text in ("Production tree", "Jobs", "Materials to buy", "Naglfar", "Capital Armor Plates",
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

    # Buy the armor plates instead: their tree goes, they're bought.
    client.post(f"/industry/manufacturing/step/{PART}", data={"csrf": csrf, "buy": "1"})
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert PART in res.plan.buy and all(s.type_id != GEL for s in res.plan.steps)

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


def test_tech2_row_uses_the_decryptor(client, seeded, monkeypatch):
    from app.models import SdeType
    from app.services import mfg
    _setup(seeded, monkeypatch)
    t = seeded.get(SdeType, PART)
    t.meta_group_id = 2                                    # pretend it's Tech II
    seeded.commit()
    mfg.clear_caches()
    csrf = _csrf(client)
    assert client.get(f"/industry/manufacturing/defaults?type_id={PART}").json()["kind"] == "t2"
    client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": PART, "units": "5",
                                                     "decryptor": str(ACC)})
    seeded.expire_all()
    r = mfg.project_data(mfg.draft(seeded))["rows"][0]
    assert (r["me"], r["te"], r["kind"]) == (4, 14, "t2")

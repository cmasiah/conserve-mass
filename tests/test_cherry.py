"""Cherry Repository: pasted containers, hull and part counts, search, alerts."""
import re

from tests.test_blueprints_esi import fake  # noqa: F401 (fixture)

import pytest
from sqlalchemy import select

from app.models import CherryBox, CherryItem, SdeGroup, SdeProduct, SdeType

BP_NAGLFAR, BP_PHOENIX = 22457, 19725
NAGLFAR, PHOENIX = 19722, 19724
FTL, TRIG = 21027, 21028


@pytest.fixture()
def sde(db):
    db.add(SdeGroup(group_id=485, name="Dreadnought", category_id=6))
    db.add(SdeGroup(group_id=547, name="Carrier", category_id=6))
    for tid, name, grp in ((NAGLFAR, "Naglfar", 485), (PHOENIX, "Phoenix", 547),
                           (BP_NAGLFAR, "Naglfar Blueprint", 1), (BP_PHOENIX, "Phoenix Blueprint", 1),
                           (FTL, "Ladar-FTL Interlink Communicator", 2), (TRIG, "R-O Trigger Neurolink Conduit", 2)):
        db.add(SdeType(type_id=tid, name=name, group_id=grp, category_id=17, volume=1.0, published=True))
    db.add(SdeProduct(blueprint_type_id=BP_NAGLFAR, activity="manufacturing", type_id=NAGLFAR, quantity=1))
    db.add(SdeProduct(blueprint_type_id=BP_PHOENIX, activity="manufacturing", type_id=PHOENIX, quantity=1))
    db.commit()


@pytest.fixture()
def client(db):
    from fastapi.testclient import TestClient
    from starlette.requests import Request

    from app.main import app

    async def fake_login(request: Request):
        request.session["user"] = {"character_id": 1, "name": "Boss"}
        return {"ok": True}
    app.add_api_route("/__test/login", fake_login)
    c = TestClient(app)
    c.get("/__test/login")
    try:
        yield c
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__test/login"]


def _fill(db, name, text):
    from app.services import cherry
    box = cherry.box_named(db, name)
    out = cherry.fill_box(db, box, text)
    db.commit()
    return out


def test_mass_names_then_contents_replace_and_unknown_pastes_change_nothing(db, sde):
    from app.services import cherry
    made, dup = cherry.add_boxes(db, "Box A\nBox B\tx\nbox a\n\n")
    db.commit()
    assert (made, dup) == (2, 1)
    kinds, units, bad = _fill(db, "Box A", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1\nR-O Trigger Neurolink Conduit\t300\nNope\t3")
    assert (kinds, units, bad) == (2, 302, ["Nope"])
    assert _fill(db, "Box A", "Nothing Real\t4")[0] == 0          # a bad paste leaves the box alone
    assert sum(i.quantity for i in db.scalars(select(CherryItem))) == 302
    _fill(db, "box a", "R-O Trigger Neurolink Conduit\t10")       # same name replaces
    assert [(b["name"], b["units"]) for b in cherry.boxes(db)] == [("Box A", 10), ("Box B", 0)]


def test_names_resolve_from_the_sde_and_copies_vs_originals(db, sde):
    from app.services import cherry
    _fill(db, "Vault", "Phoenix Blueprint (Copy)\t1\nPhoenix Blueprint (Original)\t1\nLadar-FTL Interlink Communicator\t7")
    kinds = {(i.type_id, i.kind): i.quantity for i in db.scalars(select(CherryItem))}
    assert kinds == {(BP_PHOENIX, "bpc"): 1, (BP_PHOENIX, "bpo"): 1, (FTL, "item"): 7}
    assert {p["name"] for p in cherry.parts(db)} == {"Ladar-FTL Interlink Communicator"}   # no "Type 123"


def test_hulls_by_class_low_and_out_and_where_is_it(db, sde):
    from app.services import cherry
    _fill(db, "Box 1", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1\nNaglfar Blueprint\t1\nPhoenix Blueprint\t1")
    _fill(db, "Box 2", "Naglfar Blueprint\t1")
    g = {x["label"]: x for x in cherry.hull_groups(db)}
    dread, carrier = g["Dreadnoughts"]["hulls"][0], g["Carriers"]["hulls"][0]
    assert dread["name"] == "Naglfar" and dread["count"] == 4 and dread["state"] == "ok"
    assert dread["boxes"][0] == ("Box 1", 3)
    assert carrier["count"] == 1 and carrier["state"] == "low"           # one left: alert
    assert [p["name"] for p in cherry.low_parts(db)] == ["Phoenix hull copies"]
    assert [(f["box"], f["qty"]) for f in cherry.find(db, "naglfar")] == [("Box 1", 3), ("Box 2", 1)]
    _fill(db, "Box 1", "Naglfar Blueprint\t1")                              # Phoenix leaves: it shows as out
    out = {h["name"]: h["state"] for x in cherry.hull_groups(db) for h in x["hulls"]}
    assert out["Phoenix"] == "out"


def test_part_categories_minimums_and_alert(db, sde):
    from app.services import cherry
    _fill(db, "Parts", "Ladar-FTL Interlink Communicator\t7\nR-O Trigger Neurolink Conduit\t3")
    cherry.save_rules(db, {"catmin:FTLs": "10"})
    db.commit()
    by = {g["label"]: g for g in cherry.part_groups(db)}
    assert set(by) == {"FTLs", "Triggers"} and by["FTLs"]["low"] == 1 and by["Triggers"]["low"] == 0
    assert [p["name"] for p in cherry.low_parts(db)] == ["Ladar-FTL Interlink Communicator"]


def test_pages_render_and_forms_work(db, client, sde):
    page = client.get("/cherry").text
    assert "Where is it?" in page
    page = client.get("/cherry?tab=containers").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/cherry/boxes", data={"csrf": token, "names": "Box A\nBox B"}, follow_redirects=False)
    assert r.status_code == 303
    r = client.post("/cherry/fill", data={"csrf": token, "name": "Box A", "text": "Naglfar Blueprint\t2\nR-O Trigger Neurolink Conduit\t5"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert db.scalar(select(CherryBox).where(CherryBox.name == "Box A")) is not None
    page = client.get("/cherry").text
    assert "Naglfar" in page and "Trigger" in page and "? Type" not in page
    assert "Box A" in client.get("/cherry?q=naglfar").text
    assert "Naglfar Blueprint\t2" in client.get("/cherry/export.txt").text
    assert client.get("/cherry?tab=parts").status_code == 200           # old bookmark


# ------------------------------------------------------------------ Aldois's contracts

ALDOIS = 2119000001


def _aldois(db):
    from tests.test_blueprints_esi import _add_char
    _add_char(db, ALDOIS, "Aldois", "esi-contracts.read_character_contracts.v1")
    db.commit()


def _contract(cid, status, issued):
    return {"contract_id": cid, "type": "item_exchange", "issuer_id": ALDOIS, "status": status,
            "date_issued": issued, "price": 5_000_000, "title": ""}


def test_contracts_come_off_stock_once_and_not_if_pasted_afterwards(db, sde, fake):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from app.models import CherryBox
    from app.services import cherry, cherry_contracts as cc
    _fill(db, "Box 1", "Naglfar Blueprint\t1\nNaglfar Blueprint\t1\nNaglfar Blueprint\t1\nLadar-FTL Interlink Communicator\t7")
    later = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _aldois(db)
    fake({("GET", f"/characters/{ALDOIS}/contracts"): [
              _contract(1, "outstanding", later), _contract(2, "finished", later), _contract(3, "deleted", later),
              {**_contract(4, "outstanding", later), "type": "courier"}],
          ("GET", f"/characters/{ALDOIS}/contracts/1/items/"): [{"type_id": BP_NAGLFAR, "quantity": 1, "is_included": True, "is_blueprint_copy": True}],
          ("GET", f"/characters/{ALDOIS}/contracts/2/items/"): [{"type_id": BP_NAGLFAR, "quantity": 1, "is_included": True, "is_blueprint_copy": True},
                                                               {"type_id": FTL, "quantity": 2, "is_included": True}],
          ("GET", f"/characters/{ALDOIS}/contracts/3/items/"): [{"type_id": BP_NAGLFAR, "quantity": 1, "is_included": True, "is_blueprint_copy": True}]})
    assert cc.tracked(db).name == "Aldois"
    asyncio.run(cc.sync_contracts())
    db.expire_all()
    assert len(cc.contracts(db)) == 3                       # the courier one is ignored
    hull = {x["label"]: x for x in cherry.hull_groups(db)}["Dreadnoughts"]["hulls"][0]
    assert hull["count"] == 1 and hull["contracted"] == 2    # 3 pasted − posted − accepted (deleted doesn't count)
    assert {p["name"]: p["have"] for p in cherry.parts(db)}["Ladar-FTL Interlink Communicator"] == 5
    assert any(f["qty"] < 0 for f in cherry.find(db, "naglfar"))
    # The container is pasted again after those contracts: its new count already reflects them.
    box = db.scalar(select(CherryBox))
    box.pasted_at = datetime.now(timezone.utc) + timedelta(hours=2)
    db.commit()
    assert {x["label"]: x for x in cherry.hull_groups(db)}["Dreadnoughts"]["hulls"][0]["count"] == 3


def test_fill_can_save_in_place_without_a_page_reload(db, client, sde):
    page = client.get("/cherry?tab=containers").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/cherry/fill", data={"csrf": token, "name": "Box A", "text": "Naglfar Blueprint\t2"},
                    headers={"x-requested-with": "fetch"})
    d = r.json()
    assert d["ok"] and d["row"] == {"name": "Box A", "kinds": 1, "units": 2, "copies": 2}
    assert client.post("/cherry/fill", data={"csrf": token, "name": "Box A", "text": "zzz\t1"},
                       headers={"x-requested-with": "fetch"}).json()["ok"] is False


def test_unowned_hulls_show_but_never_alert_and_groups_follow_the_rules(db, sde):
    from app.services import cherry
    # never-held hulls appear (so you can see what's missing) without raising alerts
    g = {x["label"]: x for x in cherry.hull_groups(db)}
    assert {h["name"]: h["state"] for h in g["Carriers"]["hulls"]} == {"Phoenix": "never"}
    assert cherry.low_parts(db) == []
    # class overrides by name; freighters apart from industrial
    for tid, name, grp in ((30001, "Charon", 513), (30002, "Rorqual", 883), (30003, "Orca", 941), (30004, "Squall", 1000)):
        db.add(SdeGroup(group_id=grp, name={513: "Freighter", 883: "Capital Industrial Ship", 941: "Industrial Command Ship", 1000: "Combat Frigate"}[grp], category_id=6))
        db.add(SdeType(type_id=tid, name=name, group_id=grp, category_id=6, volume=1.0, published=True))
        db.add(SdeProduct(blueprint_type_id=tid + 1000, activity="manufacturing", type_id=tid, quantity=1))
    db.commit()
    g = {x["label"]: [h["name"] for h in x["hulls"]] for x in cherry.hull_groups(db)}
    assert g["Freighters"] == ["Charon"] and sorted(g["Industrial"]) == ["Orca", "Rorqual", "Squall"]


def test_part_sorting_components_structures_neuro(db, sde):
    from app.services import cherry
    rows = [(40001, "Capital Thermonuclear Trigger Unit", 873, "Capital Construction Components", 17),
            (40002, "Metenox Moon Drill", 1000, "Structure Moon Drill", 65),
            (40003, "Neurolink Protection Cell", 10, "Intermediate", 17),
            (40004, "Programmable Purification Membrane", 11, "Intermediate", 17)]
    for tid, name, gid, gname, cat in rows:
        db.add(SdeGroup(group_id=gid, name=gname, category_id=cat))
        db.add(SdeType(type_id=tid, name=name, group_id=gid, category_id=cat, volume=1.0, published=True))
        db.add(SdeType(type_id=tid + 100, name=name + " Blueprint", group_id=9, category_id=9, volume=1.0, published=True))
        db.add(SdeProduct(blueprint_type_id=tid + 100, activity="manufacturing", type_id=tid, quantity=1))
    db.commit()
    _fill(db, "Vault", "Capital Thermonuclear Trigger Unit Blueprint\t1\nMetenox Moon Drill Blueprint\t1\n"
                       "Neurolink Protection Cell Blueprint\t2\nProgrammable Purification Membrane Blueprint\t3\nR-O Trigger Neurolink Conduit\t4")
    by = {g["label"]: [p["name"] for p in g["rows"]] for g in cherry.part_groups(db)}
    assert by["Capital components"] == ["Capital Thermonuclear Trigger Unit Blueprint"]
    assert by["Structures"] == ["Metenox Moon Drill Blueprint"]
    assert sorted(by["Neuro & Genetics"]) == ["Neurolink Protection Cell Blueprint", "Programmable Purification Membrane Blueprint"]
    assert by["Triggers"] == ["R-O Trigger Neurolink Conduit"]

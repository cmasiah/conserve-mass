"""Cherry Repository: another corp's blueprints and hangars, kept apart from everything else."""
import asyncio
import re

import pytest
from sqlalchemy import func, select

from tests.test_blueprints_esi import NOW, _add_char, fake  # noqa: F401 (fixture)
from tests.test_db_locking import ALL_SCOPES

CHERRY_CORP = 98999999
ALDOIS = 2119000001
OFFICE, CAN, HULL = 1040000000101, 1040000000102, 1040000000103
STATION = 60003760
BP_NAGLFAR, BP_PHOENIX, BP_RORQ = 22457, 19725, 28352      # blueprint type ids (any numbers)
NAGLFAR, PHOENIX, RORQ = 19722, 19724, 28352


def _a(item, type_id, loc, flag, qty=1, single=False):
    return {"item_id": item, "type_id": type_id, "location_id": loc, "location_flag": flag,
            "location_type": "item", "quantity": qty, "is_singleton": single}


ASSETS = [
    _a(OFFICE, 27, STATION, "OfficeFolder", single=True),
    _a(CAN, 3297, OFFICE, "CorpSAG3", single=True),                 # container, division 3
    _a(1001, 21027, CAN, "Unlocked", 4),                            # 4 parts in the container
    _a(1002, 21027, OFFICE, "CorpSAG5", 6),                         # 6 more, division 5
    _a(2001, BP_NAGLFAR, OFFICE, "CorpSAG1", single=True),          # blueprints also appear here
]
BPS = [{"item_id": 2000 + i, "type_id": BP_NAGLFAR, "location_id": OFFICE,
        "location_flag": "CorpSAG1", "quantity": -2, "runs": 1, "material_efficiency": 0,
        "time_efficiency": 0} for i in range(3)] + [
    {"item_id": 2100, "type_id": BP_PHOENIX, "location_id": CAN, "location_flag": "Unlocked",
     "quantity": -2, "runs": 2, "material_efficiency": 0, "time_efficiency": 0}]


def _routes():
    return {("GET", f"/corporations/{CHERRY_CORP}/blueprints"): BPS,
            ("GET", f"/corporations/{CHERRY_CORP}/assets"): ASSETS,
            ("GET", f"/corporations/{CHERRY_CORP}/divisions"):
                {"hangar": [{"division": 3, "name": "Components"}]},
            ("POST", f"/corporations/{CHERRY_CORP}/assets/names"):
                [{"item_id": CAN, "name": "Phoenix parts"}]}


def _link(db):
    from app.esi.sso import CHERRY_SCOPES
    from app.models import Setting
    _add_char(db, ALDOIS, "Aldois", ALL_SCOPES + " " + " ".join(CHERRY_SCOPES), corp=CHERRY_CORP,
              track_skills=False, track_slots=False, track_industry=False, track_assets=False)
    db.add(Setting(key="cherry:character_id", value=str(ALDOIS)))
    db.commit()


def test_sync_fills_only_cherry_tables_through_aldois(db, fake):
    from app.models import Asset, Blueprint, CherryAsset, CherryBlueprint
    from app.services import cherry
    _link(db)
    f = fake(_routes())
    asyncio.run(cherry.sync_cherry())
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(CherryBlueprint)) == 4
    assert not list(db.scalars(select(CherryAsset)))       # hangar stock is no longer read from ESI
    bp = db.get(CherryBlueprint, 2100)
    assert bp.division == 3 and bp.place == "Phoenix parts"
    # Nothing leaked into the shared tables, and only Aldois's token was used.
    assert db.scalar(select(func.count()).select_from(Blueprint)) == 0
    assert db.scalar(select(func.count()).select_from(Asset)) == 0
    assert {t for _m, _p, t in f.calls if t} == {f"tok{ALDOIS}"}
    assert cherry.status(db)["ok"] and cherry.division_names(db)[3] == "Components"


def test_refused_by_esi_says_so_and_keeps_old_data(db, fake):
    from app.services import cherry
    _link(db)
    fake({("GET", f"/corporations/{CHERRY_CORP}/blueprints"): (403, {"error": "no role"}),
          ("GET", f"/corporations/{CHERRY_CORP}/assets"): (403, {"error": "no role"})})
    asyncio.run(cherry.sync_cherry())
    st = cherry.status(db)
    assert not st["ok"] and "roles" in st["msg"]


def test_missing_scopes_ask_for_a_relink(db, fake):
    from app.models import Setting
    from app.services import cherry
    _add_char(db, ALDOIS, "Aldois", ALL_SCOPES, corp=CHERRY_CORP)
    db.add(Setting(key="cherry:character_id", value=str(ALDOIS)))
    db.commit()
    f = fake(_routes())
    asyncio.run(cherry.sync_cherry())
    assert "Link the character again" in cherry.status(db)["msg"] and not f.calls


def test_the_apps_own_syncs_never_use_aldois(db, fake):
    from app.services.assets import sync_assets
    from app.services.industry import sync_blueprints
    _link(db)
    f = fake({("GET", "/characters/*/blueprints"): [], ("GET", "/characters/*/assets"): []})
    asyncio.run(sync_blueprints())
    asyncio.run(sync_assets())
    assert not [c for c in f.calls if c[2] == f"tok{ALDOIS}" or str(CHERRY_CORP) in c[1]]


def test_division_filter_hides_what_isnt_watched(db, fake):
    from app.services import cherry
    _link(db)
    fake(_routes())
    asyncio.run(cherry.sync_cherry())
    lines, total = cherry.blueprint_lines(db)
    assert total == 4
    cherry.set_divisions(db, [3])
    db.commit()
    lines, total = cherry.blueprint_lines(db)
    assert total == 1 and lines[0].count == 1             # only the Phoenix copy in division 3
    assert cherry.parts(db) == []                          # no ESI stock; parts come from pasted containers


def _paste_ten(db):
    from app.models import CherryAsset
    from app.services import cherry
    db.add(CherryAsset(item_id=-1, type_id=21027, quantity=10, division=None, place="Box", source="paste"))
    cherry._put(db, cherry.KNOWN_KEY, [21027])
    db.commit()


def test_parts_categories_minimums_and_zero_stock(db, fake):
    from app.models import EntityName
    from app.services import cherry
    _link(db)
    fake(_routes())
    asyncio.run(cherry.sync_cherry())
    _paste_ten(db)
    db.merge(EntityName(entity_id=21027, name="Phoenix Core Temperature Unit", category="inventory_type"))
    cherry.save_rules(db, {"cats": "FTLs: ftl\nCore Temps: core temperature\nGenetics:",
                           "catmin:Core Temps": "12"})
    db.commit()
    p = cherry.parts(db)
    assert p[0]["category"] == "Core Temps" and p[0]["have"] == 10 and p[0]["min"] == 12 and p[0]["low"]
    # An explicit minimum wins; 0 turns the alert off.
    cherry.save_rules(db, {"itemmin:21027": "5"})
    db.commit()
    assert not cherry.parts(db)[0]["low"]
    cherry.save_rules(db, {"itemmin:21027": "50"})
    db.commit()
    assert cherry.low_parts(db)
    # Used up completely: it's still listed, at zero, and still low.
    from app.models import CherryAsset
    db.query(CherryAsset).delete()
    db.add(CherryAsset(item_id=9, type_id=3, quantity=1, division=1, place=""))
    db.commit()
    gone = [x for x in cherry.parts(db) if x["type_id"] == 21027][0]
    assert gone["have"] == 0 and gone["low"]


def test_low_stock_raises_one_alert_once(db, fake):
    from app.models import Notification
    from app.services import alerts, cherry
    _link(db)
    fake(_routes())
    asyncio.run(cherry.sync_cherry())
    _paste_ten(db)
    cherry.save_rules(db, {"itemmin:21027": "50"})
    db.commit()
    assert alerts.queue_alerts(db) == 1
    assert alerts.queue_alerts(db) == 0                    # still low: no second ping
    n = db.scalars(select(Notification).where(Notification.kind == "cherry_low")).one()
    assert "10 of 50" in n.title and n.url.endswith("/cherry?tab=parts")


def test_hulls_group_copies_by_class(db, fake):
    from app.models import SdeGroup, SdeProduct, SdeType
    from app.services import cherry
    _link(db)
    fake(_routes())
    asyncio.run(cherry.sync_cherry())
    db.add(SdeGroup(group_id=485, name="Dreadnought", category_id=6))
    db.add(SdeGroup(group_id=547, name="Carrier", category_id=6))
    db.add(SdeType(type_id=NAGLFAR, name="Naglfar", group_id=485))
    db.add(SdeType(type_id=PHOENIX, name="Phoenix", group_id=547))
    db.add(SdeProduct(blueprint_type_id=BP_NAGLFAR, activity="manufacturing", type_id=NAGLFAR, quantity=1))
    db.add(SdeProduct(blueprint_type_id=BP_PHOENIX, activity="manufacturing", type_id=PHOENIX, quantity=1))
    db.commit()
    g = {x["label"]: x for x in cherry.hull_groups(db)}
    assert g["Dreadnoughts"]["hulls"][0]["name"] == "Naglfar" and g["Dreadnoughts"]["hulls"][0]["count"] == 3
    assert g["Carriers"]["total"] == 1 and "Jump Freighters" not in g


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
        app.router.routes[:] = [r for r in app.router.routes
                                if getattr(r, "path", "") != "/__test/login"]


def test_pages_render_and_setup_comes_first_until_linked(db, client, fake):
    from app.services import cherry
    html = client.get("/cherry").text
    assert "Link the character" in html and "Blueprints</a>" not in html
    _link(db)
    fake(_routes())
    asyncio.run(cherry.sync_cherry())
    for tab in ("blueprints", "hulls", "parts", "setup"):
        r = client.get(f"/cherry?tab={tab}")
        assert r.status_code == 200, tab
    assert "Cherry Repository" in client.get("/hauling").text   # in the menu
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/cherry?tab=setup").text).group(1)
    r = client.post("/cherry/divisions", data={"csrf": csrf, "div": ["3"]}, follow_redirects=False)
    assert r.status_code == 303 and cherry.watched_divisions(db) == {3}
    r = client.post("/cherry/stop", data={"csrf": csrf}, follow_redirects=False)
    db.expire_all()
    assert cherry.character_id(db) is None


def test_linking_for_cherry_keeps_the_pilot_out_of_everything_else(db):
    from app.esi.sso import CHERRY_SCOPES, TokenResult
    from app.models import Character, Setting
    from app.web.routes.auth import save_login
    tok = TokenResult(character_id=ALDOIS, character_name="Aldois", access_token="a",
                      refresh_token="r", expires_at=NOW, scopes=list(CHERRY_SCOPES))
    save_login(tok, {"corporation_id": CHERRY_CORP}, {"name": "Cherry", "ticker": "CH"}, False,
               "cherry")
    db.expire_all()
    ch = db.get(Character, ALDOIS)
    assert ch.link_role == "member"
    assert not (ch.track_skills or ch.track_slots or ch.track_industry or ch.track_assets
                or ch.queue_alerts)
    assert db.get(Setting, "cherry:character_id").value == str(ALDOIS)


def test_pasted_containers_count_as_stock_replace_by_name_and_survive_a_sync(db):
    from app.models import CherryAsset, SdeType
    from app.services import cherry
    db.merge(SdeType(type_id=21027, name="Core Temperature Regulator", group_id=1, category_id=17, volume=1.0, published=True))
    db.merge(SdeType(type_id=21028, name="Genetic Lattice", group_id=1, category_id=17, volume=1.0, published=True))
    db.commit()
    n, bad = cherry.import_container(db, "Warehouse 1", "Core Temperature Regulator\t300\nGenetic Lattice\t5\nNot An Item\t9")
    db.commit()
    assert n == 2 and bad == ["Not An Item"]
    cherry.import_container(db, "Warehouse 2", "Core Temperature Regulator\t200")
    db.commit()
    have = {p["type_id"]: p["have"] for p in cherry.parts(db)}
    assert have[21027] == 500 and have[21028] == 5
    cherry.import_container(db, "warehouse 1".title(), "Core Temperature Regulator\t10")    # same name replaces
    db.commit()
    assert {p["type_id"]: p["have"] for p in cherry.parts(db)}[21027] == 210
    assert [b["label"] for b in cherry.containers(db)] == ["Warehouse 1", "Warehouse 2"]
    db.execute(__import__("sqlalchemy").delete(CherryAsset).where(CherryAsset.source == "esi"))
    db.commit()
    assert len(cherry.containers(db)) == 2
    assert cherry.remove_container(db, "Warehouse 2") == 1


def test_parts_tab_takes_a_pasted_container_without_a_linked_character(db, client):
    import re as _re
    page = client.get("/cherry?tab=parts").text
    assert "Save container" in page
    token = _re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/cherry/containers", data={"csrf": token, "label": "Box A", "text": "Tritanium\t5"}, follow_redirects=False)
    assert r.status_code == 303

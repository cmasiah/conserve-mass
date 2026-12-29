"""Assets + Materials: placement, sync (incl. volume), watches, targets, pages."""
import asyncio
import time
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from tests.test_blueprints_esi import (  # noqa: F401 (fixture)
    CAN, CORP, DIRECTOR_SCOPES, NOW, OFFICE, STATION, STRUCTURE, _add_char, fake,
)

TATARA = 1040111111111
SOTIYO = 1040222222222
INNER = 1040000000009


def _a(item, type_id, loc, flag, qty=1, singleton=False):
    return {"item_id": item, "type_id": type_id, "location_id": loc, "location_flag": flag,
            "location_type": "item", "quantity": qty, "is_singleton": singleton}


CORP_ASSETS = [
    _a(OFFICE, 27, STATION, "OfficeFolder", singleton=True),           # NPC station office
    _a(CAN, 17366, OFFICE, "CorpSAG3", singleton=True),                 # can in division 3
    _a(INNER, 17366, CAN, "Unlocked", singleton=True),                  # can inside the can
    _a(10, 34, INNER, "Unlocked", 5_000_000),                           # Tritanium, nested
    _a(11, 34, OFFICE, "CorpSAG1", 1_000_000),                          # Tritanium, division 1
    _a(12, 16672, SOTIYO, "CorpSAG2", 400),                             # Tenebrex? in structure
    _a(13, 21027, TATARA, "CorpSAG4", 90),                              # Capital part in Tatara
]


# ------------------------------------------------------------------ placement

def test_place_rows_works_out_site_division_and_container_path():
    from app.services.assets import place_rows
    rows = {r["item_id"]: r for r in place_rows("corporation", CORP, CORP_ASSETS)}
    assert rows[10]["site_id"] == STATION and rows[10]["division"] == "CorpSAG3"
    assert rows[10]["container_id"] == INNER
    assert rows[10]["container_path"] == f",{CAN},{INNER},"
    assert (rows[11]["site_id"], rows[11]["division"], rows[11]["container_id"]) == \
        (STATION, "CorpSAG1", None)
    assert (rows[12]["site_id"], rows[12]["division"]) == (SOTIYO, "CorpSAG2")
    assert rows[CAN]["division"] == "CorpSAG3" and rows[CAN]["container_path"] == ""


def test_place_rows_personal_hangar_and_a_fitted_ship():
    from app.services.assets import place_rows
    ship = 1050000000001
    raw = [_a(ship, 28844, TATARA, "Hangar", singleton=True),      # a Rhea
           _a(20, 33400, ship, "LoSlot0", singleton=True),          # fitted module
           _a(21, 34, TATARA, "Hangar", 500)]
    rows = {r["item_id"]: r for r in place_rows("character", 1, raw)}
    assert rows[20]["site_id"] == TATARA and rows[20]["container_id"] == ship
    assert rows[21]["site_id"] == TATARA and rows[21]["container_id"] is None


# ------------------------------------------------------------------ sync

def _routes(personal):
    from tests.test_blueprints_esi import STATION as ST
    return {
        ("GET", f"/corporations/{CORP}/assets"): CORP_ASSETS,
        ("GET", "/characters/*/assets"): personal,
        ("POST", f"/corporations/{CORP}/assets/names"):
            lambda p, ids, t: [{"item_id": i, "name": {CAN: "Minerals", INNER: "Overflow"}.get(i, "None")}
                               for i in ids],
        ("POST", "/characters/*/assets/names"): lambda p, ids, t: [],
        ("GET", f"/universe/stations/{ST}"): {"name": "Some Station", "system_id": 30000142},
        ("GET", f"/universe/structures/{SOTIYO}"): {"name": "AC2E-3 - Sotiyo", "solar_system_id": 30002001},
        ("GET", f"/universe/structures/{TATARA}"): {"name": "AC2E-3 - Tatara", "solar_system_id": 30002001},
        ("GET", "/universe/systems/*"): {"name": "AC2E-3", "security_status": -0.4},
        ("GET", "/universe/types/34"): {"name": "Tritanium", "group_id": 18},
        ("GET", "/universe/types/*"): {"name": "Thing", "group_id": 1},
        ("GET", "/universe/groups/18"): {"name": "Mineral", "category_id": 4},
        ("GET", "/universe/groups/*"): {"name": "Stuff", "category_id": 6},
    }


def test_sync_stores_corp_and_personal_assets_with_names_and_no_lock(db, fake):
    """Also: the same item in two owners' lists (moved between syncs) doesn't break it."""
    from app.models import Asset, AssetNode, Location
    from app.services.assets import sync_assets
    _add_char(db, 2116000001, "CEO", DIRECTOR_SCOPES, is_admin=True, link_role="director")
    _add_char(db, 2116000002, "Builder", DIRECTOR_SCOPES, track_industry=False)  # a Member
    db.commit()
    f = fake(_routes([_a(30, 34, TATARA, "Hangar", 777)]))
    asyncio.run(sync_assets())
    assert f.locked == []
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(Asset).where(
        Asset.owner_type == "corporation")) == len(CORP_ASSETS)
    # Both pilots' lists contain the same item (the fake returns one list for both): the
    # later list wins instead of failing, so it's stored once.
    assert db.scalar(select(func.count()).select_from(Asset).where(
        Asset.owner_type == "character")) == 1
    assert db.get(AssetNode, CAN).name == "Minerals"
    assert db.get(Location, SOTIYO).name == "AC2E-3 - Sotiyo"

    calls = len(f.calls)
    asyncio.run(sync_assets())          # cache still valid: no asset calls again
    assert not [c for c in f.calls[calls:] if c[1].endswith("/assets")]


def test_sync_handles_a_large_asset_list_quickly(db, fake):
    """~30k stacks over 3 pages (a big corp) stores in one go without slowing down."""
    from app.models import Asset
    from app.services.assets import sync_assets
    _add_char(db, 2116000001, "CEO", DIRECTOR_SCOPES, is_admin=True, link_role="director",
              track_assets=False)
    db.commit()
    big = [_a(OFFICE, 27, STATION, "OfficeFolder", singleton=True)] + \
          [_a(2_000_000 + i, 34 + (i % 400), OFFICE, f"CorpSAG{1 + i % 7}", 10 + i)
           for i in range(30_000)]
    pages = [big[i:i + 10_000] for i in range(0, len(big), 10_000)]

    def corp_assets(path, json, token):
        return pages[0]
    routes = _routes([])
    routes[("GET", f"/corporations/{CORP}/assets")] = corp_assets
    f = fake(routes)
    from app.esi import client as esi

    async def paged(db_, key, path, token=None, params=None, paged=True):  # 3 pages of data
        await f.request("GET", path)
        return esi.EsiResult(data=big, not_modified=False, expires_at=None)
    import app.services.industry as ind
    orig = esi.get_cached_paged
    esi.get_cached_paged = paged
    try:
        t0 = time.monotonic()
        asyncio.run(sync_assets())
        took = time.monotonic() - t0
    finally:
        esi.get_cached_paged = orig
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(Asset)) == len(big)
    assert took < 20, took
    assert ind is not None


# ------------------------------------------------------------------ watches + materials

def _store(db):
    from app.services.assets import store
    store(db, "corporation", CORP, CORP_ASSETS)
    store(db, "character", 7, [_a(40, 34, TATARA, "Hangar", 100)])
    db.commit()


def test_watch_kinds_select_the_right_stacks(db):
    from app.models import Asset
    from app.services.assets import toggle_watch, watch_filter
    _store(db)

    def watched():
        return sorted(a.item_id for a in db.scalars(select(Asset).where(watch_filter(db))))
    assert watched() == []
    assert toggle_watch(db, "container", CAN, label="Minerals")
    db.commit()
    assert watched() == [10, INNER]                         # everything inside, nested too
    toggle_watch(db, "division", STATION, CORP, "CorpSAG1")
    db.commit()
    assert 11 in watched()
    toggle_watch(db, "personal", TATARA, 7)
    db.commit()
    assert 40 in watched() and 13 not in watched()           # not the corp's Tatara stock
    assert not toggle_watch(db, "container", CAN)            # second click unwatches
    db.commit()
    assert 10 not in watched()


def test_materials_totals_targets_and_lists(db):
    from app.models import AssetWatch, MaterialTarget, TypeInfo
    from app.services.assets import clipboard_text
    from app.web.routes.assets import material_lines
    _store(db)
    db.add(TypeInfo(type_id=34, name="Tritanium", group_id=18, group_name="Mineral",
                    category_id=4, market_group_id=1))
    db.add(TypeInfo(type_id=21027, name="Capital Armor Plates", group_name=
                    "Capital Construction Components", category_id=17, market_group_id=1))
    db.add(AssetWatch(kind="site", target_id=STATION))
    db.add(AssetWatch(kind="site", target_id=TATARA))
    db.add(MaterialTarget(type_id=34, min_qty=10_000_000, max_qty=None))
    db.add(MaterialTarget(type_id=21027, min_qty=None, max_qty=50))
    db.commit()
    sections, every = material_lines(db, "watched")
    # Items whose group isn't looked up yet still show, at the end, so nothing hides.
    assert list(sections) == ["Minerals", "Capital components", "Not categorized yet"]
    trit = next(ln for ln in every if ln.type_id == 34)
    assert trit.quantity == 6_000_100            # 5m nested + 1m div 1 + 100 personal
    assert trit.short == 3_999_900
    caps = next(ln for ln in every if ln.type_id == 21027)
    assert caps.excess == 40
    assert clipboard_text([("Tritanium", 3_999_900), ("Zero", 0)]) == "Tritanium 3999900"


# ------------------------------------------------------------------ pages

@pytest.fixture()
def client(db):
    from fastapi.testclient import TestClient
    from starlette.requests import Request
    from app.main import app

    async def login(request: Request):
        request.session["user"] = {"character_id": 1, "name": "Boss"}
        request.session["csrf"] = "t"
        return {}
    app.add_api_route("/__test/login6", login)
    c = TestClient(app)
    c.get("/__test/login6")
    yield c
    app.router.routes[:] = [r for r in app.router.routes
                            if getattr(r, "path", "") != "/__test/login6"]


def test_assets_page_search_watch_and_export(client, db):
    from app.models import AssetWatch, EntityName, Location
    _store(db)
    db.add(EntityName(entity_id=34, name="Tritanium", category="inventory_type"))
    db.add(Location(location_id=TATARA, name="AC2E-3 - Tatara", system_id=30002001,
                    system_name="AC2E-3", kind="structure"))
    db.commit()
    html = client.get("/industry/assets?q=trit").text
    assert "Tritanium" in html and "6,000,100" in html
    assert "AC2E-3 - Tatara" in html and "📦 Minerals" not in html   # name not fetched yet
    r = client.post("/industry/assets/watch", data={
        "csrf": "t", "kind": "system", "target": 30002001, "label": "AC2E-3",
        "back": "/industry/assets"}, follow_redirects=False)
    assert r.status_code == 303 and db.scalar(select(func.count()).select_from(AssetWatch)) == 1
    txt = client.get("/industry/assets/export.txt?watched=1").text
    # Watching AC2E-3 covers everything in its structures: corp and personal stock.
    assert txt.splitlines() == ["Tritanium 100", "Type 21027 90"]


def test_the_assets_page_is_light_and_adds_the_hangar_up_once(client, db):
    """The slowest page: stacks are added up in the database, a row's hover cards are worked
    out once, the tree's stars and pins share one form each instead of a form per place, and
    the item list is kept for a minute while nothing is written."""
    import re
    from sqlalchemy import event
    from app.db import engine
    from app.models import Asset, EntityName, Location
    from app.web.routes import assets as routes
    _store(db)
    db.add(EntityName(entity_id=34, name="Tritanium", category="inventory_type"))
    db.add(Location(location_id=TATARA, name="AC2E-3 - Tatara", system_id=30002001, system_name="AC2E-3", kind="structure"))
    db.commit()
    stacks = db.scalar(select(func.count()).select_from(Asset).where(Asset.type_id == 34))
    total = db.scalar(select(func.sum(Asset.quantity)).where(Asset.type_id == 34))
    rows, _names = routes._filtered(db, "trit", 0, "", "", 0, False)
    assert sum(r.stacks for r in rows) == stacks and sum(r.quantity for r in rows) == total and len(rows) <= stacks
    html = client.get("/industry/assets?q=trit&ships=show").text
    row = html.split('class="sortable assets-table"')[1].split("<tr")[2]
    assert f'data-v="{total}">{total:,}</td>' in row and f'<td class="num" data-v="{stacks}">{stacks}</td>' in row    # every stack still counted
    assert 'data-pop="/industry/assets/item/34/window?bpc=0&amp;ships=show"' in row         # only the filters that are set
    card = re.search(r"data-tip-rows='([^']*)'", row).group(1)
    assert '"In"' in card and '"Held by"' in card and '"Quantity"' not in card              # the card adds; the row already has the amount
    assert "wn-more" in row and "places" in row                                             # in several places: the list is a hover card
    tree = html.split('id="places-tree"')[1].split("</aside>")[0]
    assert tree.count("<form") == 0 and tree.count('class="star') >= 3                      # no form per place
    assert html.count('id="watch-go"') == 1 and html.count('id="pin-go"') == 1
    star = re.search(r'<button type="button" class="star[^"]*" data-w="([^"]+)" data-l="([^"]+)"', tree)
    kind, target, owner_id, division = star.group(1).split("|")
    assert kind in ("system", "site", "division", "personal", "container") and int(target)
    assert 'data-pin="AC2E-3"' in tree and "/industry/assets?site=" in tree and "&watched=0" not in tree
    js = open("app/web/static/assets.js").read()
    assert "button.star[data-w]" in js and "watch-go" in js and "pin-go" in js
    # The shared form's fields are what the route takes: a star's data saves a watch.
    r = client.post("/industry/assets/watch", data={"csrf": "t", "kind": kind, "target": target, "owner_id": owner_id,
                                                    "division": division, "label": star.group(2)},
                    headers={"X-Requested-With": "fetch"})
    assert r.json() == {"ok": True, "on": True}

    # Kept: the same view again reads no asset rows; a write (here: the watch above) made it fresh once.
    client.get("/industry/assets?q=trit&ships=show")
    seen = []
    listen = lambda conn, cur, statement, *a: seen.append(statement)       # noqa: E731
    event.listen(engine, "before_cursor_execute", listen)
    try:
        again = client.get("/industry/assets?q=trit&ships=show")
    finally:
        event.remove(engine, "before_cursor_execute", listen)
    assert not [q for q in seen if "GROUP BY assets.type_id" in q] and 'lines;desc="kept"' in again.headers["server-timing"].replace(" ", "")
    assert f"{total:,}" in again.text
    db.add(Asset(item_id=987654321, owner_type="character", owner_id=1, type_id=34, quantity=5, location_id=TATARA,
                 location_flag="Hangar", site_id=TATARA, division="", container_path=""))
    db.commit()
    assert f"{total + 5:,}" in client.get("/industry/assets?q=trit&ships=show").text         # a write: added up afresh


def test_materials_page_and_saving_targets_with_k_m_suffixes(client, db):
    from app.models import AssetWatch, MaterialTarget, TypeInfo
    _store(db)
    db.add(TypeInfo(type_id=34, name="Tritanium", group_name="Mineral", category_id=4,
                    market_group_id=1))
    db.add(AssetWatch(kind="site", target_id=STATION))
    db.commit()
    from app.db import utcnow
    from app.models import MarketPrice
    db.add(MarketPrice(type_id=34, jita_buy=4.0, jita_sell=4.5, source="fuzzwork", updated_at=utcnow()))
    db.commit()
    html = client.get("/industry/materials").text
    assert "Minerals" in html and 'name="min_34"' in html
    # ISK tied up: per category in its header and in total (6,000,000 x 4 ISK = 24M).
    assert "Tied up" in html and "24.00M" in html and "fold-isk" in html and "Collapse all" in html
    r = client.post("/industry/materials/targets",
                    data={"csrf": "t", "min_34": "10m", "max_34": "2.5b", "scope": "watched"},
                    follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    t = db.get(MaterialTarget, 34)
    assert (t.min_qty, t.max_qty) == (10_000_000, 2_500_000_000)
    html = client.get("/industry/materials").text
    assert "buy 4,000,000" in html
    assert client.get("/industry/materials/export.txt?list=shopping").text == "Tritanium 4000000"
    # Janice link: the same buy list, sent to Janice as a saved appraisal at Jita buy
    assert 'class="small mat-janice-b"' in html and "Janice link</button>" in html
    import httpx
    from app.services import prices
    from app.services.hauling_v2 import janice
    sent = {}

    def post(url, params=None, content=b"", headers=None, **kw):
        sent.update(url=url, params=params, body=content.decode(), key=headers.get("X-ApiKey"))
        return httpx.Response(200, json={"code": "AbC123x"}, request=httpx.Request("POST", url))
    mp = __import__("pytest").MonkeyPatch()
    mp.setattr(janice.httpx, "post", post)
    prices.set_janice_key(db, "k-123"); db.commit()
    r = client.post("/industry/materials/janice", data={"csrf": "t", "scope": "watched"}).json()
    assert r == {"ok": True, "url": "https://janice.e-351.com/a/AbC123x", "msg": "Janice link ready, priced at Jita buy."}
    assert sent["body"] == "Tritanium 4000000" and sent["key"] == "k-123" and sent["url"].endswith("/api/rest/v2/appraisal")
    assert sent["params"]["market"] == 2 and sent["params"]["pricing"] == "buy" and sent["params"]["persist"] == "true"
    mp.setattr(janice.httpx, "post", lambda url, **kw: httpx.Response(403, request=httpx.Request("POST", url)))
    assert client.post("/industry/materials/janice", data={"csrf": "t", "scope": "watched"}).json() == \
        {"ok": False, "msg": "No link: Janice refused the key."}
    mp.undo()
    assert client.post("/industry/materials/janice", data={"csrf": "x", "scope": "watched"}).status_code in (400, 403)


def test_blueprint_quantity_codes_become_one_each_and_copies_are_listed_apart(client, db):
    """ESI gives blueprints quantity -1 (original) / -2 (copy). They must count as 1 each."""
    from app.models import Asset, EntityName, TypeInfo
    from app.services.assets import store
    store(db, "character", 7, [
        _a(50, 23919, TATARA, "Hangar", -1, True),       # Avatar Blueprint (original)
        _a(51, 23919, TATARA, "Hangar", -2, True),       # Avatar Blueprint (copy)
        _a(52, 23919, TATARA, "Hangar", -2, True),
        _a(53, 60000, TATARA, "Hangar", 3),              # a SKIN, category not looked up
        _a(54, 34, TATARA, "Hangar", 500),
    ])
    db.add_all([EntityName(entity_id=23919, name="Avatar Blueprint", category="inventory_type"),
                EntityName(entity_id=60000, name="Nomad Kopis Edge SKIN", category="inventory_type"),
                EntityName(entity_id=34, name="Tritanium", category="inventory_type"),
                TypeInfo(type_id=23919, name="Avatar Blueprint", category_id=9)])
    db.commit()
    assert {a.quantity for a in db.query(Asset).filter(Asset.type_id == 23919)} == {1}
    assert db.query(Asset).filter(Asset.is_bpc.is_(True)).count() == 2
    html = client.get("/industry/assets?kind=bp").text
    assert "Avatar Blueprint (Copy)" in html and "Tritanium" not in html
    assert "✓ Blueprints</a>" in html and "chip kind-on on" in html
    export = client.get("/industry/assets/export.txt").text
    assert "Avatar Blueprint 1" in export and "Avatar Blueprint (Copy) 2" in export
    skins = client.get("/industry/assets?kind=skin").text
    assert "Nomad Kopis Edge SKIN" in skins and "Avatar Blueprint" not in skins
    # Several kinds add together; crossed-out kinds are left out, and Copy list / .txt follow.
    both = client.get("/industry/assets/export.txt?kind=bp,skin").text
    assert "Avatar Blueprint 1" in both and "Nomad Kopis Edge SKIN 3" in both and "Tritanium" not in both
    rest = client.get("/industry/assets/export.txt?skip=bp,skin").text
    assert rest.strip() == "Tritanium 500"
    page = client.get("/industry/assets?skip=bp").text
    assert "✕ Blueprints</a>" in page and "chip kind-off off" in page and "Avatar Blueprint" not in page
    assert "skip=bp,skin" in page or "skip=skin,bp" in page or "&skip=bp" in page
    # Pictures: blueprints use the bp / bpc art (their /icon is blank); SKINs a badge.
    assert "/types/23919/bpc?" in html and "/types/23919/bp?" in client.get("/industry/assets").text
    assert 'class="type-icon type-skin"' in skins and "/types/60000/" not in skins
    # Old SKINs end in "(Permanent)" and still count as SKINs.
    db.add(EntityName(entity_id=60001, name="Rhea Ironblood SKIN (Permanent)", category="inventory_type"))
    store(db, "character", 8, [_a(55, 60001, TATARA, "Hangar", 1)])
    db.commit()
    assert "Rhea Ironblood SKIN (Permanent)" in client.get("/industry/assets?kind=skin").text


def test_owner_filter_pins_and_quiet_watch(client, db):
    from app.models import Character, Location
    _store(db)
    db.add(Character(character_id=7, name="Hauler Seven", corporation_id=CORP))
    db.add(Location(location_id=TATARA, name="AC2E-3 - Tatara", system_id=30002001,
                    system_name="AC2E-3", kind="structure"))
    db.commit()
    corp_only = client.get("/industry/assets?who=corp").text
    personal = client.get("/industry/assets?who=char:7").text
    assert "Hauler Seven (personal)" in personal and "Hauler Seven (personal)" not in corp_only
    assert '<option value="char:7"' in personal and 'placeholder="Search.."' in personal
    # Pin a system: it's listed first and marked.
    r = client.post("/industry/assets/pin", data={"csrf": "t", "system": "AC2E-3"},
                    headers={"X-Requested-With": "fetch"})
    assert r.json() == {"ok": True, "on": True}
    html = client.get("/industry/assets").text
    assert html.index('data-sys="AC2E-3"') < html.index('data-sys="', html.index("places-tree") + 1) + 1
    assert 'class="place-sys pinned"' in html
    # A star from the page saves without a redirect or a flash message.
    r = client.post("/industry/assets/watch", data={
        "csrf": "t", "kind": "site", "target": TATARA, "label": "Tatara"},
        headers={"X-Requested-With": "fetch"})
    assert r.status_code == 200 and r.json() == {"ok": True, "on": True}
    assert "Watching Tatara" not in client.get("/industry/assets").text


def test_materials_stockpile_view_breaks_down_by_watched_place_and_shopping_mode(client, db):
    from app.models import AssetWatch, TypeInfo
    _store(db)
    db.add(TypeInfo(type_id=34, name="Tritanium", group_name="Mineral", category_id=4,
                    market_group_id=1))
    db.add(AssetWatch(kind="container", target_id=INNER, label="Inner can"))
    db.add(AssetWatch(kind="division", target_id=STATION, owner_id=CORP, division="CorpSAG1",
                      label="Station › Division 1"))
    db.commit()
    html = client.get("/industry/materials").text
    assert "2 places" in html and "Inner can" in html and "Station › Division 1" in html
    assert 'id="materials" class=""' in html                         # stockpile view
    assert "Buy / sell" in html and "Status" not in html
    assert 'id="materials" class="shop-mode"' in client.get("/industry/materials?mode=shop").text
    r = client.post("/industry/materials/targets", data={"csrf": "t", "min_34": "1", "scope": "watched"},
                    follow_redirects=False)
    assert r.headers["location"].endswith("mode=shop")


def test_type_category_is_learnt_from_the_group(db, monkeypatch):
    """Types in a group seen before used to be stored without a category."""
    from app.esi import client as esi
    from app.models import TypeInfo
    from app.services.type_info import resolve_types
    db.add(TypeInfo(type_id=1, name="A Blueprint", group_id=105, group_name="Frigate Blueprint",
                    category_id=9, market_group_id=0))
    db.add(TypeInfo(type_id=2, name="B Blueprint", group_id=105, group_name="Frigate Blueprint",
                    category_id=None, market_group_id=0))
    db.commit()

    async def get(path, token=None, params=None):
        return {"name": "C Blueprint", "group_id": 105, "market_group_id": 0}
    monkeypatch.setattr(esi, "get", get)
    got = asyncio.run(resolve_types(db, {1, 2, 3}))
    assert got[2].category_id == 9 and got[3].category_id == 9


def test_places_stars_full_partial_and_container_icon(client, db):
    from app.models import AssetNode, AssetWatch
    _store(db)
    db.add(AssetWatch(kind="container", target_id=INNER, label="Inner can"))
    db.commit()
    html = client.get("/industry/assets").text
    assert 'class="star partial"' in html          # the station / division holding the can
    assert 'class="star on"' in html                # the can itself
    assert '<details class="watched-strip">' in html   # closed at first
    node = db.get(AssetNode, INNER)
    assert f"/types/{node.type_id}/icon" in html


def test_stock_levels_per_stockpile_feed_the_shopping_list(client, db):
    from app.models import AssetWatch, PlaceTarget, TypeInfo
    _store(db)
    db.add(TypeInfo(type_id=34, name="Tritanium", group_name="Mineral", category_id=4,
                    market_group_id=1))
    inner = AssetWatch(kind="container", target_id=INNER, label="Inner can")
    div1 = AssetWatch(kind="division", target_id=STATION, owner_id=CORP, division="CorpSAG1",
                      label="Station › Division 1")
    db.add_all([inner, div1])
    db.commit()
    inner_id = inner.id
    r = client.post("/industry/materials/targets",
                    data={"csrf": "t", "scope": "watched", f"pmin_34_{inner.id}": "6m",
                          f"pmin_34_{div1.id}": "1m"}, follow_redirects=False)
    assert r.status_code == 303
    db.expire_all()
    assert db.get(PlaceTarget, (34, inner.id)).min_qty == 6_000_000
    html = client.get("/industry/materials?mode=shop").text
    assert "buy 1,000,000" in html and "· Inner can" in html            # 5m in the can, min 6m
    assert f'name="pmin_34_{inner.id}"' in html and "places-pill" in html
    assert client.get("/industry/materials/export.txt?list=shopping").text == "Tritanium 1000000"
    # Unwatching a stockpile drops its levels.
    client.post("/industry/assets/watch", data={"csrf": "t", "kind": "container", "target": INNER})
    db.expire_all()
    assert db.get(PlaceTarget, (34, inner_id)) is None


def test_fitted_ships_and_their_contents_are_hidden_until_asked_for(client, db):
    from app.models import Asset, EntityName, TypeInfo
    ship = 1_050_000_000_001
    for tid, name, cat in ((28844, "Rhea", 6), (33400, "Bulkhead", 7), (34, "Tritanium", 4),
                           (11129, "Packaged Rhea", 6)):
        db.add(TypeInfo(type_id=tid, name=name, category_id=cat))
        db.add(EntityName(entity_id=tid, name=name, category="inventory_type"))
    rows = [(ship, 28844, TATARA, None, True, 1), (20, 33400, ship, ship, True, 1),
            (21, 34, ship, ship, False, 900),            # in the ship's cargo
            (22, 34, TATARA, None, False, 500), (23, 11129, TATARA, None, False, 1)]
    for item, tid, loc, cont, single, qty in rows:
        db.add(Asset(item_id=item, owner_type="character", owner_id=1, type_id=tid, quantity=qty,
                     location_id=loc, site_id=TATARA, container_id=cont, is_singleton=single,
                     container_path=f",{cont}," if cont else ""))
    db.commit()
    txt = client.get("/industry/assets/export.txt").text.splitlines()
    assert txt == ["Packaged Rhea 1", "Tritanium 500"]           # default: hidden
    r = client.get("/industry/assets?ships=show")
    assert 'class="tgl-link on"' in r.text and r.cookies.get("assets_ships") == "show"
    client.cookies.set("assets_ships", "show")
    txt = client.get("/industry/assets/export.txt").text.splitlines()
    assert "Rhea 1" in txt and "Bulkhead 1" in txt and "Tritanium 1400" in txt
    html = client.get("/industry/assets?ships=hide").text
    assert 'class="tgl-link off"' in html and "(1 left out)" in html


def test_restock_takes_from_the_same_system_first_and_shows_on_the_command_center(client, db):
    """A place under its own minimum is filled from your other watched places: what each holds
    above its own minimum, a place in the same system first (a freighter trip), then the biggest
    holder, and only the rest is bought. Each trip is a card on the Command Center, worked out
    from the stock each time: nothing is stored, so it goes when the stock is there."""
    from app.models import Asset, AssetWatch, EntityName, Location, PlaceTarget, SdeType, TypeInfo
    from app.services import restock
    from app.services.hauling_v2 import board
    NEAR = 1040000000009
    db.add(TypeInfo(type_id=34, name="Tritanium", category_id=4))
    db.add(EntityName(entity_id=34, name="Tritanium", category="inventory_type"))
    if db.get(SdeType, 34) is None:
        db.add(SdeType(type_id=34, name="Tritanium", group_id=18, category_id=4, volume=0.01, packaged_volume=0.01))
    for lid, name, sysn in ((TATARA, "AC2E-3 - Tatara", "AC2E-3"), (NEAR, "AC2E-3 - Fortizar", "AC2E-3"),
                            (SOTIYO, "R3W-XU - Sotiyo", "R3W-XU")):
        db.add(Location(location_id=lid, name=name, system_id=1, system_name=sysn, kind="structure"))
    home, near, far = (AssetWatch(kind="site", target_id=TATARA, label="Build hangar"),
                       AssetWatch(kind="site", target_id=NEAR, label="Next door"),
                       AssetWatch(kind="site", target_id=SOTIYO, label="Staging"))
    db.add_all([home, near, far])
    db.flush()
    for n, (site, qty) in enumerate(((TATARA, 100), (NEAR, 300), (SOTIYO, 700)), 1):
        db.add(Asset(item_id=n, owner_type="character", owner_id=1, type_id=34, quantity=qty, location_id=site, site_id=site))
    db.add(PlaceTarget(watch_id=home.id, type_id=34, min_qty=1000, max_qty=None))
    db.add(PlaceTarget(watch_id=far.id, type_id=34, min_qty=200, max_qty=None))     # Staging keeps 200 of its 700
    db.commit()
    p = restock.plan(db)
    assert len(p) == 1 and p[0]["label"] == "Build hangar"
    item = p[0]["items"][0]
    assert (item["have"], item["short"], item["buy"]) == (100, 900, 100)
    # the smaller pile next door goes first; Staging gives only what is above its own minimum
    assert [(h["label"], h["qty"], h["local"]) for h in item["hauls"]] == [("Next door", 300, True), ("Staging", 500, False)]
    page = client.get("/industry/materials").text
    assert "Restock" in page and "same system" in page and "Create haul tasks" not in page and "Auto haul tasks" not in page
    assert client.post("/industry/materials/restock", data={"action": "tasks"}).status_code in (404, 405)

    trips = restock.moves(db)
    assert [(t["frm"], t["to"], t["local"], t["m3"]) for t in trips] == [("Next door", "Build hangar", True, 3.0),
                                                                        ("Staging", "Build hangar", False, 5.0)]
    cards = {c["key"]: c for c in board.board(db)["lanes"]["ready"] if c["key"].startswith("restock:")}
    local, jump = (cards[f"restock:{t['id']}"] for t in trips)
    assert local["title"] == "Restock · Build hangar" and "IN-SYSTEM" in local["pills"] and not local["selectable"]
    assert jump["selectable"] and jump["sub"] == "R3W-XU → AC2E-3" and ["Tritanium", "500", "5 m³"] in jump["tip"]
    assert board.restock_sims(db, [t["id"] for t in trips]) == [
        {"kind": "courier", "frm": "R3W-XU", "to": "AC2E-3", "m3": 5.0, "ref": f"restock:{trips[1]['id']}"}]
    deck = client.get("/hauling-v2").text
    assert "Restock · Build hangar" in deck and f'value="restock:{trips[1]["id"]}"' in deck
    drawer = client.get(f"/hauling-v2/card?key=restock:{trips[1]['id']}").text
    assert "Tritanium" in drawer and "Staging → Build hangar" in drawer.replace("&gt;", ">") and "Minimums on Materials" in drawer
    assert client.get(f"/hauling-v2?restock={trips[1]['id']}").status_code == 200           # ticked: planned as a run

    # bought on the spot (or hauled in): the stock is there, so the trips are gone
    db.get(Asset, 1).quantity = 1000
    db.commit()
    assert restock.plan(db) == [] and restock.moves(db) == []
    assert not [c for c in board.board(db)["lanes"]["ready"] if c["key"].startswith("restock:")]


def test_ship_browser_finds_cyno_ships_and_splits_fit_from_cargo(client, db):
    from app.models import AssetNode, EntityName, TypeInfo
    from app.services import assets as svc
    VEN, CYNO, OZ, MINER, STRUCT = 32880, 21096, 16273, 32881, 1040333333333
    for tid, name, cat, grp in ((VEN, "Venture", 6, "Frigate"), (CYNO, "Cynosural Field Generator I", 7, "Cyno"),
                                (OZ, "Liquid Ozone", 4, "Ice Product"), (MINER, "Miner II", 7, "Mining Laser")):
        db.add(TypeInfo(type_id=tid, name=name, category_id=cat, group_name=grp))
        db.add(EntityName(entity_id=tid, name=name, category="inventory_type"))
    raw = [_a(500, VEN, STRUCT, "Hangar", singleton=True),
           _a(501, CYNO, 500, "HiSlot0"), _a(502, MINER, 500, "HiSlot1"),
           _a(503, OZ, 500, "Cargo", 450),
           _a(510, VEN, STRUCT, "Hangar", singleton=True)]
    svc.store(db, "character", 1, raw)
    db.merge(AssetNode(item_id=500, owner_type="character", owner_id=1, parent_id=STRUCT, type_id=VEN, name="Cyno Venture"))
    db.commit()
    page = client.get("/industry/ships").text
    assert "Cyno Venture" in page and "Venture" in page and "450 ozone" in page and "2 assembled ships" in page
    assert "High slots" in page and "Cargo hold" in page
    # Ozone is the drop alone (the amount on its hover); the ship's class has its own column
    assert '>💧</span>' in page and "💧 Ozone" not in page and 'data-tip="450 ozone aboard"' in page
    assert '<th data-sort="text">Category</th>' in page and '<td class="small ship-cat" data-v="Frigate">Frigate</td>' in page
    assert '<span class="small muted">Frigate</span>' not in page
    cy = client.get("/industry/ships?cyno=any").text
    assert "Cyno Venture" in cy and cy.count('class="grp-row multi"') == 1
    # Assets: searching a ship type points at them; opening a ship separates fit from cargo.
    a = client.get("/industry/assets?q=venture").text
    assert "2 assembled ships" in a and "/industry/ships?q=venture" in a and "Include fitted ships" in a
    a = client.get(f"/industry/assets?site={STRUCT}&container=500").text
    assert 'class="card fit-card"' in a and "Fitted" in a and "Carried" in a and "Cynosural Field Generator I" in a
    # The sidebar has its own Assets section with Ships under it.
    assert 'data-sec="assets"' in a and 'href="/industry/ships"' in a
    # Click a ship: a fit window with each module on its slot, and the cargo underneath.
    assert 'data-fit="500"' in page
    win = client.get("/industry/ships/500/fit").text
    assert "Copy EFT" in win and "Multi-buy" in win and "[" in win.split("clip-src")[1][:200]
    assert "fw-ring" in win and win.count('class="fw-slot') == 2 and "Cynosural Field Generator I" in win
    assert "Liquid Ozone" in win and "450" in win and "Cargo hold" in win
    assert client.get("/industry/ships/424242/fit").status_code == 404


def test_materials_shopping_list_lives_in_a_side_panel(client, db):
    html = client.get("/industry/materials").text
    assert 'id="dock"' in html and "Copy buy list" in html and "Copy sell list" in html and "Copy stockpile" in html
    assert "/static/dock.js" in html and "data-dock-pin" in html and "Disable button hide" in html
    assert 'class="grid mat-lists"' not in html and html.count('class="shop-toggle"') == 1
    assert html.index("Materials") < html.index("Ships") if "Ships" in html else True
    assert 'class="fold-tools fold-tools-left"' in html or "Expand all" not in html
    nav = client.get("/industry/assets").text
    assert nav.index("/industry/materials") < nav.index("/industry/ships")        # Assets, Materials, Ships


def test_every_side_dock_comes_from_the_shared_macro():
    """The pull-out behaves the same everywhere because no page builds its own: pages call
    partials/dock.html's dock() and the behaviour lives in dock.js / dock.css only."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent / "app" / "web"
    for f in (root / "templates").rglob("*.html"):
        text = f.read_text()
        if f.name == "dock.html":
            continue
        assert 'class="dock"' not in text and 'class="dock-tabs"' not in text, f"{f.name} builds its own dock: use dock()"
        assert "dock-tab" not in text or 'import dock' in text, f"{f.name} has dock tabs without the shared macro"
    for f in (root / "static").glob("*.js"):
        if f.name != "dock.js":
            assert "dock-tabs" not in f.read_text() and "peek-out" not in f.read_text(), f"{f.name} drives the dock itself"


def test_every_table_is_sortable_or_says_why_not():
    """Design law: a table is built with click-to-sort columns. Fixed-order tables (forms, statements, merged
    rows) say so with data-nosort."""
    import re
    from pathlib import Path
    bad = []
    for f in sorted(Path("app/web/templates").rglob("*.html")):
        for m in re.finditer(r"<table([^>]*)>", f.read_text()):
            if "sortable" not in m.group(1) and "data-nosort" not in m.group(1):
                bad.append(f.name)
    assert not bad, f"tables neither sortable nor marked data-nosort: {bad}"
    assert "tbody tr:hover > :first-child::before" in Path("app/web/static/app.css").read_text()   # the hover box



def test_a_blueprint_in_a_job_shows_the_job_not_unknown_location(client, db):
    """A blueprint installed in a job (copying, research, building) shows what the job is and how far
    along it is, instead of "Unknown location"; the match is by the blueprint's item id."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import Blueprint, CherryCopyJob, EntityName, IndustryJob, Location
    now = utcnow()
    db.add_all([EntityName(entity_id=t, name=n, category="inventory_type") for t, n in
                ((901, "Core Temperature Regulator Blueprint"), (902, "Apocalypse Blueprint"),
                 (903, "Armageddon Blueprint"), (904, "Rifter Blueprint"))])
    db.add_all([Blueprint(item_id=i, owner_type="corporation", owner_id=98000001, type_id=t, location_id=77, location_flag="CorpSAG1",
                          quantity=-1, material_efficiency=10, time_efficiency=16, runs=-1) for i, t in
                ((1, 901), (2, 902), (3, 903), (4, 904))])
    db.add(Location(location_id=1035000000001, name="Perimeter - Science Lab"))
    db.add(IndustryJob(job_id=10, owner_type="corporation", owner_id=98000001, installer_id=5, activity_id=5,
                       blueprint_type_id=901, blueprint_id=1, runs=20, status="active", facility_id=1035000000001,
                       start_date=now - timedelta(hours=6), end_date=now + timedelta(hours=4)))
    db.add(IndustryJob(job_id=11, owner_type="corporation", owner_id=98000001, installer_id=5, activity_id=4,
                       blueprint_type_id=902, blueprint_id=2, runs=1, status="ready",
                       start_date=now - timedelta(days=2), end_date=now - timedelta(hours=1)))
    db.add(CherryCopyJob(job_id=12, corporation_id=98000001, installer_id=5, blueprint_type_id=903, blueprint_id=3, runs=3,
                         status="active", start_date=now - timedelta(days=1), end_date=now + timedelta(days=3)))
    db.commit()
    html = client.get("/industry/blueprints").text
    import re
    assert "Copying · 60%" in html and '<i style="width: 60%"></i>' in html
    assert re.search(r"20 runs · (4h 0m|3h 59m) left · Perimeter - Science Lab", html)
    assert "ME research · done" in html and "1 run · ready to deliver" in html
    assert "Copying · 25%" in html and re.search(r"3 runs · (3d 0h|2d 23h) left", html)    # the corp copy job table too
    assert html.count(">Unknown location</span>") == 1                           # only the Rifter, sitting idle


def test_jobs_stored_without_their_blueprint_are_fetched_whole_once(db):
    """Jobs kept from before they recorded their blueprint item would stay 'unknown location' on
    the Blueprints page for as long as ESI answers 'not modified'. While any lacks it, the next
    job sync forgets the ETag and takes the whole list once; after that it checks as usual."""
    from app.models import CherryCopyJob, IndustryJob, SyncState
    from app.services import industry
    from app.db import utcnow
    now = utcnow()
    db.add(IndustryJob(job_id=21, owner_type="character", owner_id=7, installer_id=7, activity_id=1, blueprint_type_id=901,
                       runs=1, status="active", start_date=now, end_date=now + timedelta(days=1), last_seen_at=now))
    db.add(CherryCopyJob(job_id=22, corporation_id=98000001, installer_id=5, blueprint_type_id=903, runs=1, status="active",
                         start_date=now, end_date=now + timedelta(days=1), last_seen_at=now))
    for key in ("jobs:char:7", "cjobs:corp:98000001", "jobs:char:8"):
        db.add(SyncState(key=key, etag='"abc"'))
    db.flush()
    industry._refetch_if_unrecorded(db, "jobs:char:7", IndustryJob, IndustryJob.owner_type == "character", IndustryJob.owner_id == 7)
    industry._refetch_if_unrecorded(db, "jobs:char:8", IndustryJob, IndustryJob.owner_type == "character", IndustryJob.owner_id == 8)
    industry._refetch_if_unrecorded(db, "cjobs:corp:98000001", CherryCopyJob, CherryCopyJob.corporation_id == 98000001)
    assert db.get(SyncState, "jobs:char:7").etag is None and db.get(SyncState, "cjobs:corp:98000001").etag is None
    assert db.get(SyncState, "jobs:char:8").etag == '"abc"'                          # nothing missing there: left alone
    db.get(IndustryJob, 21).blueprint_id = 555
    db.get(SyncState, "jobs:char:7").etag = '"def"'
    industry._refetch_if_unrecorded(db, "jobs:char:7", IndustryJob, IndustryJob.owner_type == "character", IndustryJob.owner_id == 7)
    assert db.get(SyncState, "jobs:char:7").etag == '"def"'                          # recorded now: back to cheap checks


def test_hover_tips_never_move_an_element_that_positions_itself():
    """tips.js turns a title into data-tip when it's pointed at. A plain `[data-tip] {
    position: relative }` then beat the dock pin's own `position: absolute`, and the pin jumped
    out of its corner on hover. Such rules live in a layer, which any page rule outranks."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "app" / "web" / "static"
    bad = []
    for css in root.rglob("*.css"):
        text = css.read_text(encoding="utf-8")
        plain = re.sub(r"@layer[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", text)       # drop layered blocks
        for m in re.finditer(r"([^{}]*\[data-tip\])\s*\{[^}]*position:\s*relative", plain):
            sel = m.group(1).strip()
            if not re.search(r"\.[\w-]+\[data-tip\]$", sel):                     # one named element is fine
                bad.append(f"{css.name}: {sel}")
    assert not bad, bad


def _heavy_water(db):
    """Heavy Water with a character, in a corp hangar's container, and in a ship's fuel bay."""
    from app.models import Asset, AssetNode, Character, Corporation, EntityName, Location, Setting, TypeInfo
    db.merge(Corporation(corporation_id=98000001, name="Conserve Mass", ticker="C.MAS"))
    for cid, name in ((901, "Aldois"), (902, "Nyxx Cesaille")):
        db.merge(Character(character_id=cid, name=name, corporation_id=98000001))
    db.add_all([Location(location_id=TATARA, name="AC2E-3 - Sakura Hyperworks CDSY", system_id=30002001, system_name="AC2E-3", kind="structure"),
                Location(location_id=60012345, name="Odebeinn V - Moon 5 - Kaalakiota Corporation Factory", system_id=30002002,
                         system_name="Odebeinn", kind="station"),
                EntityName(entity_id=16272, name="Heavy Water", category="inventory_type"),
                EntityName(entity_id=28844, name="Nomad", category="inventory_type"),
                EntityName(entity_id=17366, name="Station Container", category="inventory_type"),
                TypeInfo(type_id=28844, name="Nomad", category_id=6), Setting(key="division:98000001:3", value="Fuel & Ice")])
    base = {"type_id": 16272, "location_flag": "Hangar"}
    db.add_all([
        Asset(item_id=70001, owner_type="corporation", owner_id=98000001, quantity=2_229_460, location_id=5550, site_id=TATARA,
              division="CorpSAG3", container_id=5550, container_path=",5550,", **{**base, "location_flag": "Unlocked"}),
        Asset(item_id=70002, owner_type="character", owner_id=901, quantity=73_375, location_id=60012345, site_id=60012345, **base),
        Asset(item_id=28, type_id=28844, owner_type="character", owner_id=902, quantity=1, is_singleton=True, location_id=TATARA,
              site_id=TATARA, location_flag="Hangar"),
        Asset(item_id=70003, owner_type="character", owner_id=902, quantity=5_000, location_id=28, site_id=TATARA, container_id=28,
              container_path=",28,", **{**base, "location_flag": "SpecializedFuelBay"}),
        AssetNode(item_id=5550, parent_id=TATARA, type_id=17366, name="Isotopes box", owner_type="corporation", owner_id=98000001),
        AssetNode(item_id=28, parent_id=TATARA, type_id=28844, name="Space Truck", owner_type="character", owner_id=902)])
    db.commit()


def test_an_item_opens_where_it_all_is(client, db):
    """Assets: clicking an item lists every place it's in, who holds it and in which hangar,
    container or ship; what's left out of the page for being in a ship is still listed."""
    _heavy_water(db)
    page = client.get("/industry/assets?q=heavy").text
    assert "2,302,835" in page and 'data-pop="/industry/assets/item/16272/window?' in page
    assert "Held by" in page and "Aldois" in page                                  # the hover names them too
    pop = client.get("/industry/assets/item/16272/window").text
    assert "2,302,835" in pop and "5,000 more in ships" in pop
    assert "Conserve Mass" in pop and "Fuel &amp; Ice" in pop and "Isotopes box (Station Container)" in pop
    assert "Aldois" in pop and "Odebeinn V - Moon 5" in pop
    assert "Space Truck (Nomad) · Fuel bay" in pop
    assert pop.index("2,229,460") < pop.index("73,375") < pop.rindex("5,000")      # biggest first, ships last
    mine = client.get("/industry/assets/item/16272/window?who=char:901").text      # the page's filters hold
    assert "73,375" in mine and "2,229,460" not in mine
    assert "Nowhere any more" in client.get("/industry/assets/item/99999/window").text

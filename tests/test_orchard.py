"""The Orchard: the corp-facing Cherry Orchard on its own port (sign-in, catalog, cart
orders, rounding to whole copies) and its Requests section on the Cherry page."""
import re
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)

CORP = 98000001


GAME_RUNS = {9001: 400, 9002: 20, 9003: 40, 9004: 200, 9005: 40}


def _world(db):
    from app.models import Character, Corporation
    from app.services import cherry_contracts
    db.merge(Corporation(corporation_id=1, name="Alt Indy", is_home=True))      # the app's own corp: not who signs in
    db.merge(Character(character_id=4000, name="Aldois", corporation_id=CORP))  # the tracked seller: their corp is
    cherry_contracts.choose(db, 4000)
    from app.models.cherry import CherryBox, CherryItem
    from app.models.manufacturing import SdeType
    names = {9001: "Genetic Lock Preserver Blueprint", 9002: "Neurolink Protection Cell Blueprint",
             9003: "Capital Core Temperature Regulator Blueprint", 9004: "Auto-Integrity Preservation Seal Blueprint",
             9005: "Neurolink Enhancer Reservoir Blueprint"}
    for tid, n in names.items():
        db.merge(SdeType(type_id=tid, name=n, group_id=1, category_id=9, published=True))
    from app.models.manufacturing import SdeBlueprint
    for tid, runs in GAME_RUNS.items():                    # the game's own runs per copy
        db.merge(SdeBlueprint(blueprint_type_id=tid, max_runs=runs))
    box = CherryBox(name="Box A")
    box.items = [CherryItem(type_id=t, quantity=5, kind="bpc") for t in (9001, 9002, 9003, 9004)]
    db.add(box)
    db.commit()


@pytest.fixture
def portal(db):
    from app.orchard_app import app
    _world(db)
    with TestClient(app) as c:
        yield c


def _sign_in(portal, monkeypatch, cid=555, name="Mate One", corp=CORP):
    from app.services import orchard

    async def who(code):
        return cid, name

    async def corp_now(character_id):
        return corp
    monkeypatch.setattr(orchard, "who_signed_in", who)
    monkeypatch.setattr(orchard, "corp_now", corp_now)
    monkeypatch.setattr(orchard.get_settings(), "orchard_client_id", "x", raising=False)
    import app.orchard_app as oa
    monkeypatch.setattr(oa.settings, "orchard_client_id", "id")
    monkeypatch.setattr(oa.settings, "orchard_client_secret", "s")
    monkeypatch.setattr(oa.settings, "orchard_base_url", "https://orchard.example.test")
    r = portal.get("/auth/start", follow_redirects=False)
    state = r.headers["location"].split("state=")[1]
    return portal.get(f"/auth/callback?code=c&state={state}", follow_redirects=False)


def test_rounding_is_always_up_to_whole_copies(db):
    """A copy's size is the game's runs per copy for that blueprint; nothing is kept by hand.
    A line on Orchard Users is an exception for copies made smaller."""
    from app.services import orchard as o
    assert o.rules_text(db) == "" and o.rules(db) == []                          # no built-in keyword list
    step = lambda n, game, p=o.MISC: o.step_of(n, p, o.rules(db), game)          # noqa: E731
    assert o.round_up(735, *step("Genetic Lock Preserver", 400)) == 800
    assert o.round_up(21, *step("Neurolink Protection Cell", 20)) == 40
    assert o.round_up(1, *step("Capital Armor Plates", 40, o.CAPS)) == 40
    assert o.round_up(3, *step("Life Support Backup Unit", 200)) == 200
    assert o.round_up(1, *step("Capital Armor Plates", 0, o.CAPS)) == 40          # no game data: the group's usual size
    assert o.round_up(7, *step("Unknown Widget", 0)) == 7
    o.save_rules(db, "Core Temperature = 10, exact under 5\nnot a rule")
    assert o.rules_text(db) == "Core Temperature = 10, exact under 5"
    assert o.round_up(3, *step("Capital Core Temperature Regulator", 40)) == 3   # the exception wins: exact under 5
    assert o.round_up(12, *step("Capital Core Temperature Regulator", 40)) == 20
    assert o.round_up(12, *step("Core Temperature Regulator", 400, o.ADV)) == 400   # advanced: always the game
    o.save_rules(db, "")
    assert o.rules(db) == []                                                      # cleared stays cleared
    assert o.round_up(3, *step("Genetic Hull", 40, o.HULL)) == 3                     # hulls: one at a time
    o.save_rules(db, "Genetic = 100\nnonsense")
    assert o.round_up(101, *o.step_of("Genetic Lock Preserver", o.MISC, o.rules(db))) == 200


def test_only_the_orchard_exists_on_its_port_and_it_needs_a_sign_in(portal):
    assert portal.get("/", follow_redirects=False).headers["location"] == "/login"
    assert "Log in with EVE Online" not in portal.get("/login").text          # not set up: no button
    for path in ("/cherry", "/system", "/characters", "/static/bulk.js", "/static/../config.py", "/docs", "/openapi.json"):
        assert portal.get(path, follow_redirects=False).status_code == 404
    assert portal.post("/order", json={}).status_code == 401
    assert portal.get("/img/types/9001/bpc").status_code == 401


def test_only_corp_members_get_in(portal, db, monkeypatch):
    from app.models import OrchardMember
    r = _sign_in(portal, monkeypatch, cid=777, name="Stranger", corp=12345)
    assert r.headers["location"] == "/login" and db.get(OrchardMember, 777) is None
    assert "not a member" in portal.get("/login").text
    r = _sign_in(portal, monkeypatch)
    assert r.headers["location"] == "/"
    db.expire_all()
    assert db.get(OrchardMember, 555).role == "member"


def test_a_member_browses_orders_and_sees_the_order_while_stock_stays_hidden(portal, client, db, monkeypatch):
    import re
    from app.models import Notification, OrchardOrder
    from app.services import cherry, orchard
    _sign_in(portal, monkeypatch)
    page = portal.get("/").text
    assert "Genetic Lock Preserver" in page and "Available" in page
    assert ">Stock<" not in page and 'data-stock="5"' not in page
    csrf = re.search(r'data-csrf="([^"]+)"', page).group(1)
    d = portal.post("/bulk", json={"csrf": csrf, "text": "Genetic Lock Preserver\t735\nNeurolink Protection Cell 21\nWhatever 3"}).json()
    assert {l["name"]: (l["runs"], l["copies"]) for l in d["lines"]} == {"Genetic Lock Preserver": (800, 2),
                                                                         "Neurolink Protection Cell": (40, 2)}
    assert d["unknown"] == ["Whatever 3"]
    assert portal.post("/order", json={"csrf": "bad", "lines": []}).status_code == 403
    r = portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9001, "runs": 735}, {"id": 9003, "runs": 4}], "note": "for the dread"})
    assert r.status_code == 200
    db.expire_all()
    o = db.scalars(select(OrchardOrder)).one()
    assert {(ln.name, ln.asked, ln.runs, ln.copies) for ln in o.lines} == {
        ("Genetic Lock Preserver", 735, 800, 2), ("Capital Core Temperature Regulator", 4, 40, 1)}   # no house rule left: a whole 40-run copy
    dm = db.scalars(select(Notification).where(Notification.kind == "orchard_order")).one()
    assert "Mate One" in dm.body and "• **2×** Genetic Lock Preserver · 800 runs · **wants 735**" in dm.body
    mine = portal.get("/orders").text
    assert f"#{o.id}" in mine and "pending" in mine and "asked 735" in mine
    # The admin's Cherry page: the request, then filled with a reply the member sees.
    assert 'id="requests"' not in client.get("/cherry").text and "?tab=requests" in client.get("/cherry").text   # its own tab
    admin = client.get("/cherry?tab=requests").text
    assert '<div class="ch-wrap"' not in admin and "Note and reply" in admin
    assert 'id="rq-q"' in admin and 'data-rq="pending"' in admin and 'data-st="pending"' in admin and "data-hay=" in admin
    assert 'class="ch-req-tk"' not in admin                    # two blueprints: nothing to keep track of
    # status with only a decline (contracted and delivered follow the contracts on their own)
    assert 'value="declined"' in admin and 'data-tip="Decline"' in admin and 'value="contracted"' not in admin and 'value="delivered"' not in admin
    assert 'id="requests"' in admin and "Mate One" in admin and "2×</b> Genetic Lock Preserver" in admin
    tok = re.search(r'name="csrf" value="([^"]+)"', admin).group(1)
    client.post(f"/cherry/requests/{o.id}", data={"csrf": tok, "status": "delivered", "reply": "sent it"})
    mine = portal.get("/orders").text
    assert "delivered" in mine and "sent it" in mine
    # Settings: stock for members, and an officer always sees it.
    cherry._put(db, orchard.SHOW_STOCK_KEY, True)
    db.commit()
    assert ">Stock<" in portal.get("/").text
    cherry._put(db, orchard.SHOW_STOCK_KEY, False)
    orchard.set_role(db, 555, "officer")
    db.commit()
    page = portal.get("/").text
    assert ">Stock<" in page and "officer" in page


def test_an_unavailable_blueprint_cannot_be_ordered(portal, db, monkeypatch):
    import re
    from app.models.cherry import CherryItem
    _sign_in(portal, monkeypatch)
    for it in db.scalars(select(CherryItem).where(CherryItem.type_id == 9002)):
        it.quantity = 0
    db.commit()
    page = portal.get("/").text
    assert "Unavailable" in page
    csrf = re.search(r'data-csrf="([^"]+)"', page).group(1)
    r = portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9002, "runs": 20}]})
    assert r.status_code == 400 and "Not available" in r.json()["error"]


def test_someone_who_left_the_corp_is_signed_out_at_the_hourly_check(portal, db, monkeypatch):
    from datetime import timedelta
    from app.db import utcnow
    from app.models import OrchardMember
    from app.services import orchard
    _sign_in(portal, monkeypatch)
    m = db.get(OrchardMember, 555)
    m.checked_at = utcnow() - timedelta(hours=2)
    db.commit()

    async def gone(character_id):
        return 4242
    monkeypatch.setattr(orchard, "corp_now", gone)
    assert portal.get("/", follow_redirects=False).headers["location"] == "/login"
    db.expire_all()
    assert db.get(OrchardMember, 555) is None


def test_a_matching_contract_from_the_tracked_character_fills_the_order(portal, db, monkeypatch):
    """Exactly the copies asked for, contracted to the person who ordered, after the order."""
    import re
    from datetime import timedelta
    from app.db import utcnow
    from app.models import CherryContract, CherryContractItem, OrchardOrder
    from app.services import orchard
    _sign_in(portal, monkeypatch)
    csrf = re.search(r'data-csrf="([^"]+)"', portal.get("/").text).group(1)
    portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9001, "runs": 735}, {"id": 9004, "runs": 10}]})
    db.expire_all()

    def contract(cid, items, to=555, when=None):
        c = CherryContract(contract_id=cid, status="outstanding", date_issued=when or utcnow() + timedelta(minutes=5),
                           assignee_id=to, relevant=True)
        c.items = [CherryContractItem(type_id=t, quantity=q, kind="bpc") for t, q in items]
        db.add(c)
        db.commit()
    contract(1, [(9001, 2), (9004, 1)], to=999)                                # someone else
    contract(2, [(9001, 1), (9004, 1)])                                        # one copy short
    contract(3, [(9001, 2), (9004, 1)], when=utcnow() - timedelta(days=1))     # older than the order
    assert orchard.auto_fill(db) == 0
    contract(4, [(9001, 2), (9004, 1)])
    assert orchard.auto_fill(db) == 1
    db.commit()
    o = db.scalars(select(OrchardOrder)).one()
    assert o.status == "contracted" and o.contract_id == 4
    assert "contracted" in portal.get("/orders?status=contracted").text
    c = db.get(CherryContract, 4)
    c.status = "finished"
    db.commit()
    assert orchard.auto_fill(db) == 1
    db.commit()
    assert db.scalars(select(OrchardOrder)).one().status == "delivered"


def test_wants_three_runs_three_one_run_copies_fill_it(portal, db, monkeypatch):
    """Max Run off: they ask for exactly 3 runs. The order keeps 'wants 3' (DM, Requests) and three
    1-run copies fill it as well as one full copy would."""
    import re
    from datetime import timedelta
    from app.db import utcnow
    from app.models import CherryContract, CherryContractItem, OrchardOrder
    from app.models.core import Notification
    from app.services import orchard
    _sign_in(portal, monkeypatch)
    page = portal.get("/").text
    assert 'id="or-max"' in page and "Max Run" in page
    csrf = re.search(r'data-csrf="([^"]+)"', page).group(1)
    portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9001, "runs": 3}]})
    db.expire_all()
    o = db.scalars(select(OrchardOrder)).one()
    assert (o.lines[0].asked, o.lines[0].copies) == (3, 1) and o.lines[0].runs > 3
    assert "**wants 3**" in db.scalars(select(Notification)).all()[-1].body
    c = CherryContract(contract_id=7, status="outstanding", date_issued=utcnow() + timedelta(minutes=5), assignee_id=555, relevant=True)
    c.items = [CherryContractItem(type_id=9001, quantity=2, kind="bpc")]
    db.add(c); db.commit()
    assert orchard.auto_fill(db) == 0                                         # two is neither one nor three
    c.items = [CherryContractItem(type_id=9001, quantity=3, kind="bpc")]
    db.commit()
    assert orchard.auto_fill(db) == 1


def test_the_corporation_is_the_blueprint_holders_not_the_apps_home_corp(db):
    from app.services import cherry, orchard
    _world(db)
    assert orchard.corp(db)[0] == CORP
    cherry._put(db, orchard.CORP_KEY, {"id": 777, "name": "Chosen Corp"})
    assert orchard.corp(db) == (777, "Chosen Corp")


def test_officers_get_the_stock_page_and_mark_a_blueprint_unavailable(portal, client, db, monkeypatch):
    """Officers see the tiles with numbers (no containers, settings or alert switches), and ⊘
    marks a blueprint unavailable: the shop says so, it can't be ordered, and it's logged in
    History and the report. Members can't reach any of it."""
    import re
    from app.services import cherry, orchard
    _sign_in(portal, monkeypatch)
    assert portal.get("/stock", follow_redirects=False).headers["location"] == "/"
    assert portal.get("/stock/export/all.json", follow_redirects=False).status_code in (303, 403)     # members: no export either
    csrf = re.search(r'data-csrf="([^"]+)"', portal.get("/").text).group(1)
    assert portal.post("/stock/mark", data={"csrf": csrf, "type_id": "9001", "unavailable": "1"}).status_code == 403
    orchard.set_role(db, 555, "officer")
    db.commit()
    page = portal.get("/stock").text
    assert "Large" in page and "Squish" in page and 'data-mark="9001"' in page and "Recent history" in page
    assert "Containers<" not in page and 'name="cat_name"' not in page and "Leave out" not in page
    # Export is a pop-up on this page (never a link away from it), fed from the officers' own address.
    assert 'id="exp-open">Export</button>' in page and 'id="exp-dlg" class="ch-dlg ch-exp" data-base="/stock"' in page
    assert 'href="/stock/export.txt"' not in page and "/cherry/" not in page
    assert portal.get("/static/cherry-export.js").status_code == 200
    got = portal.get("/stock/export/needed.json").json()
    assert got["label"] == "Needed" and [c["label"] for c in got["cols"]] == ["Item", "Have", "Refill", "Level", "Category"]
    saved = portal.get("/stock/export/all.csv")
    assert saved.headers["content-disposition"].startswith('attachment; filename="cherry-orchard-all-') and saved.text.startswith("Item,Have,Refill,Level,Category\n")
    assert portal.get("/stock/export/everything.txt").status_code == 404
    assert portal.get("/static/app.css").status_code == 200 and portal.get("/static/css/cherry-ore.css").status_code == 200
    assert portal.get("/static/bulk.js").status_code == 404 and portal.get("/static/../config.py").status_code == 404
    r = portal.post("/stock/mark", data={"csrf": csrf, "type_id": "9001", "unavailable": "1"})
    assert r.json() == {"ok": True, "unavailable": True, "by": "Mate One"}
    shop = portal.get("/").text
    assert 'marked by Mate One' in shop
    r = portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9001, "runs": 400}]})
    assert r.status_code == 400 and "Not available" in r.json()["error"]
    assert "MARKED UNAVAILABLE" not in portal.get("/stock/report.txt").text and "Mate One" not in cherry.report(db)   # only when asked for
    assert "MARKED UNAVAILABLE" in portal.get("/stock/report.txt?marked=1").text and "Mate One" in cherry.report(db, marked=True)
    assert re.search(r'<b>Genetic Lock Preserver</b> <i class="ch-neg">unavailable', portal.get("/stock").text)   # History › Admin
    # you, on the Cherry page: the same mark, and you can lift it
    admin = client.get("/cherry").text
    assert 'aria-pressed="true"' in admin and "Mate One" in admin
    tok = re.search(r'name="csrf" value="([^"]+)"', admin).group(1)
    assert client.post("/cherry/mark", data={"csrf": tok, "type_id": "9001", "unavailable": "0"}).json()["unavailable"] is False
    db.expire_all()
    assert 9001 not in orchard.marked(db)
    assert [m["unavailable"] for m in orchard.mark_log(db)] == [False, True]


def test_contract_to_an_alt_corp_is_carried_copied_and_matched(portal, client, db, monkeypatch):
    """'Contract to': their alt corp goes with the order (you copy it from the Requests list or
    the Discord message), and a contract to that corp fills the order."""
    import re
    from datetime import timedelta
    from app.db import utcnow
    from app.models import CherryContract, CherryContractItem, Notification, OrchardOrder
    from app.services import orchard
    _sign_in(portal, monkeypatch)

    async def corp_of(name):
        return 98111222 if name == "Mate Alt Corp" else None
    monkeypatch.setattr(orchard, "contract_to_id", corp_of)
    page = portal.get("/").text
    assert 'id="or-to"' in page and "Remembered in this browser only" in page
    csrf = re.search(r'data-csrf="([^"]+)"', page).group(1)
    portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9002, "runs": 40}], "contract_to": "  Mate  Alt Corp "})
    db.expire_all()
    o = db.scalars(select(OrchardOrder)).one()
    assert (o.contract_to, o.contract_to_id) == ("Mate Alt Corp", 98111222)
    dm = db.scalars(select(Notification).where(Notification.kind == "orchard_order")).one()
    assert "**Contract to:**\n```\nMate Alt Corp\n```" in dm.body and "**From:** Mate One" in dm.body
    admin = client.get("/cherry?tab=requests").text
    assert 'data-clip="Mate Alt Corp"' in admin and 'data-clip="Mate One"' in admin
    assert '<span class="nav-count" data-tip="Blueprint requests waiting">1</span>' in admin
    hist = portal.get("/orders?status=pending").text
    assert '<span class="or-hist-to">Mate Alt Corp</span>' in hist and "Pending" not in hist.split("Order history")[0]
    c = CherryContract(contract_id=77, status="outstanding", date_issued=utcnow() + timedelta(minutes=5),
                       assignee_id=98111222, relevant=True)
    c.items = [CherryContractItem(type_id=9002, quantity=2, kind="bpc")]
    db.add(c)
    db.commit()
    assert orchard.auto_fill(db) == 1


def test_the_shop_hides_advanced_hulls_and_puts_unavailable_last(portal, db, monkeypatch):
    """Corp mates never see (or can order) a Titan or a faction hull; what is unavailable sorts
    to the end; and the page carries the orchard backdrop and remembers its view."""
    from app.models.cherry import CherryBox, CherryItem
    from app.models.manufacturing import SdeGroup, SdeProduct, SdeType
    from app.services import orchard
    for gid, gname in ((30, "Titan"), (485, "Dreadnought")):
        db.merge(SdeGroup(group_id=gid, name=gname, category_id=6))
    for hull, bp, name, gid in ((7001, 7002, "Avatar", 30), (7003, 7004, "Naglfar", 485), (7005, 7006, "Moros", 485)):
        db.merge(SdeType(type_id=hull, name=name, group_id=gid, category_id=6, published=True))
        db.merge(SdeType(type_id=bp, name=name + " Blueprint", group_id=1, category_id=9, published=True))
        db.merge(SdeProduct(blueprint_type_id=bp, activity="manufacturing", type_id=hull, quantity=1))
    box = CherryBox(name="Hulls")
    box.items = [CherryItem(type_id=7002, quantity=1, kind="bpc"), CherryItem(type_id=7006, quantity=2, kind="bpc")]
    db.add(box)
    db.commit()
    full = {it["name"]: it for it in orchard.catalog(db)}
    shop = orchard.catalog(db, shop=True)
    assert "Avatar" in full and "Avatar" not in [it["name"] for it in shop]          # held, but advanced
    assert "Naglfar" in [it["name"] for it in shop]                                  # a standard hull with none: listed, unavailable
    flags = [it["available"] for it in shop]
    assert flags == sorted(flags, reverse=True) and not flags[-1] and flags[0]
    _sign_in(portal, monkeypatch)
    page = portal.get("/").text
    shop = page.split('id="or-reminder"')[0] + page.split("</dialog>")[-1]          # (the reminder names hulls of its own)
    assert "Avatar" not in shop and "Moros" in page and page.index(">Moros<") < page.index(">Naglfar<")
    assert 'class="or-orchard"' in page and "fuse.js" in page
    lines, unknown = orchard.parse_bulk(db, "Avatar\t1")
    assert not lines and unknown                                                     # can't be asked for in bulk either
    assert "Browse the orchard." in portal.get("/orders").text and 'class="or-orchard"' in portal.get("/orders").text
    js = portal.get("/static/orchard/orchard.js").text
    assert "orchard.view." in js and "keep('avail'" in js


def test_the_eye_hides_a_blueprint_or_a_whole_category_from_members(portal, client, db, monkeypatch):
    """Officers hide one blueprint or a whole category with the eye; members stop seeing it and
    can't order it. Other parts start hidden. Members can't use the eye."""
    import re
    from app.models.cherry import CherryBox, CherryItem
    from app.models.manufacturing import SdeType
    from app.services import cherry, orchard
    db.merge(SdeType(type_id=9050, name="Random Widget", group_id=1, category_id=17, published=True))
    box = CherryBox(name="Junk")
    box.items = [CherryItem(type_id=9050, quantity=3, kind="item")]
    db.add(box)
    db.commit()
    hulls, groups = cherry.hull_groups(db), cherry.part_groups(db)
    labels = {p["type_id"]: g["label"] for g in groups for p in g["rows"]}
    assert labels[9050] == cherry.OTHER
    vis = orchard.visibility(db, hulls, groups)
    assert vis["cats"]["part:" + cherry.OTHER] is True and vis["tiles"][9001] is False          # Other parts: hidden to start
    names = lambda: [it["name"] for it in orchard.catalog(db, shop=True)]    # noqa: E731
    assert "Random Widget" not in names() and "Genetic Lock Preserver" in names()
    _sign_in(portal, monkeypatch)
    csrf = re.search(r'data-csrf="([^"]+)"', portal.get("/").text).group(1)
    assert portal.post("/stock/hide", data={"csrf": csrf, "key": "t:9001", "hidden": "1"}).status_code == 403   # a member
    orchard.set_role(db, 555, "officer")
    db.commit()
    page = portal.get("/stock").text
    assert 'data-hide="t:9001"' in page and 'data-hide="cat:part:' in page and "/stock/hide" in page
    assert "savedAdv === null ? true" in page                                    # officers start with advanced hulls hidden
    assert portal.post("/stock/hide", data={"csrf": csrf, "key": "t:9001", "hidden": "1"}).json() == {"ok": True, "hidden": True}
    assert portal.post("/stock/hide", data={"csrf": csrf, "key": "nonsense", "hidden": "1"}).status_code == 400
    db.expire_all()
    assert "Genetic Lock Preserver" not in names() and 'data-id="9001"' not in portal.get("/").text
    r = portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9001, "runs": 400}]})
    assert r.status_code == 400
    cat = "part:" + labels[9002]
    portal.post("/stock/hide", data={"csrf": csrf, "key": "cat:" + cat, "hidden": "1"})
    db.expire_all()
    assert "Neurolink Protection Cell" not in names()
    assert 'class="ch-cat ch-cat-hid"' in portal.get("/stock").text and "ch-hid" in portal.get("/stock").text
    portal.post("/stock/hide", data={"csrf": csrf, "key": "cat:part:" + cherry.OTHER, "hidden": "0"})          # show Other parts after all
    db.expire_all()
    assert "Random Widget" in names()
    assert "savedAdv === null ? false" in client.get("/cherry").text             # you: unchanged
    # every eye click is kept for History > Admin, with who; the page can show contracts or admin actions only
    log = orchard.admin_log(db)
    assert [(e["name"], e["action"]) for e in log][-1] == ("Genetic Lock Preserver", "hidden from members")
    assert log[0]["action"] == "shown to members" and log[0]["name"].endswith("(category)") and all(e["by"] == "Mate One" for e in log)
    stock = portal.get("/stock").text
    assert 'data-hist="contracts"' in stock and 'data-hist="admin"' in stock and "hidden from members" in stock
    # the officers' page: the orchard behind it, no lone Overview tab, the tools beside the title
    assert 'class="or-orchard"' in stock and "or-bough" in stock and "fuse.js" in stock
    assert ">Overview" not in stock and "ch-head-tools" in stock and stock.count('id="rep-open"') == 1
    mine = client.get("/cherry").text
    assert ">Overview" in mine and "ch-head-tools" not in mine and mine.count('id="rep-open"') == 1
    assert "or-sway" in portal.get("/static/orchard/orchard-bar.css").text
    # ⊘ on a category title, left of the eye: the whole category unavailable, one History line
    from html import escape
    ecat = escape(cat)
    assert stock.index('data-markcat="' + ecat + '"') < stock.index('data-hide="cat:' + ecat + '"')
    r = portal.post("/stock/mark-category", data={"csrf": csrf, "cat": cat, "unavailable": "1"}).json()
    db.expire_all()
    assert r["ok"] and r["unavailable"] and set(r["ids"]) <= set(orchard.marked(db)) and 9002 in orchard.marked(db)
    top = orchard.admin_log(db)[0]
    assert (top["name"], top["action"]) == (labels[9002] + " (category)", "unavailable")
    assert sum(1 for e in orchard.admin_log(db) if e["action"] == "unavailable") == 1
    assert 'data-markcat="' + ecat + '" aria-pressed="true"' in portal.get("/stock").text
    assert portal.post("/stock/mark-category", data={"csrf": csrf, "cat": cat, "unavailable": "0"}).json()["unavailable"] is False
    db.expire_all()
    assert 9002 not in orchard.marked(db)
    assert portal.post("/stock/mark-category", data={"csrf": csrf, "cat": "part:Nope", "unavailable": "1"}).status_code == 400
    # the Stock page's own Settings pull-out: Hide Advanced Hulls, and officers set the color numbers (not the categories)
    stock = portal.get("/stock").text
    assert 'data-dock="cherry-set"' in stock and "Hide Advanced Hulls" in stock and 'action="/stock/settings"' in stock
    assert "Color at or under" in stock and "Colour" not in stock and 'name="cat_name"' not in stock
    before = cherry.cats(db)
    form = {"csrf": csrf, "th_parts_y": "30", "th_parts_o": "20", "th_parts_r": "10", "th_hulls_y": "6", "th_hulls_o": "4", "th_hulls_r": "2",
            "cat_old": "", "cat_name": "Sneaky", "cat_words": "x", "cat_items": ""}
    assert portal.post("/stock/settings", data=form, follow_redirects=False).status_code == 303
    db.expire_all()
    assert cherry.thresholds(db) == {"parts": [30, 20, 10], "hulls": [6, 4, 2]} and cherry.cats(db) == before
    top = orchard.admin_log(db)[:2]                                        # logged under History > Admin, with who
    assert {e["name"] for e in top} == {"Parts colors", "Hulls colors"} and all(e["by"] == "Mate One" for e in top)
    assert any(e["action"].endswith("→ 30 / 20 / 10") for e in top)
    portal.post("/stock/settings", data=form)                              # the same numbers again: nothing new
    db.expire_all()
    assert sum(1 for e in orchard.admin_log(db) if e["name"].endswith(" colors")) == 2
    portal.post("/stock/settings", data={**form, "csrf": "wrong", "th_parts_y": "99"})
    db.expire_all()
    assert cherry.thresholds(db)["parts"][0] == 30
    mine = client.get("/cherry").text
    assert "Hide Advanced Hulls" in mine and 'action="/cherry/settings"' in mine and 'name="cat_name"' in mine
    assert 'data-tip-head="Advanced hulls"' in mine
    # the members' list: fixed columns, and stock in the color numbers
    shop = portal.get("/").text
    assert '<col class="c-ct">' in shop and 'class="num or-sk b' in shop
    # a filter with nothing members can see is not offered
    assert 'data-preset="Structures"' not in shop and 'data-preset="Hull"' not in shop and 'data-preset=""' in shop


def test_advanced_components_take_the_games_runs_per_copy(portal, db, monkeypatch):
    """An advanced component's copy size is the game's own (400, 800...), per blueprint: no keyword
    line decides for it. Everything else takes the game's size too, unless an exception is written."""
    from app.models.manufacturing import SdeBlueprint
    from app.services import cherry, orchard
    cherry._put(db, cherry.ITEM_CAT_KEY, {"9001": cherry.T2_PROD, "9002": cherry.T2_PROD, "9003": cherry.T2_PROD})
    for tid, runs in ((9001, 800), (9002, 400), (9004, 999)):
        db.merge(SdeBlueprint(blueprint_type_id=tid, max_runs=runs))
    orchard.save_rules(db, "Genetic = 200\nNeurolink = 20")              # keywords that would have caught them
    db.commit()
    cat = {it["id"]: it for it in orchard.catalog(db)}
    assert cat[9001]["preset"] == orchard.ADV and (cat[9001]["step"], cat[9002]["step"]) == (800, 400)
    assert cat[9003]["step"] == 40
    assert cat[9004]["preset"] != orchard.ADV and cat[9004]["step"] == 999   # everything else takes the game's size too
    orchard.save_rules(db, "Auto-Integrity = 100\nGenetic = 200")
    db.commit()
    cat = {it["id"]: it for it in orchard.catalog(db)}
    assert cat[9004]["step"] == 100 and cat[9001]["step"] == 800          # an exception wins, but never for advanced
    _sign_in(portal, monkeypatch)
    import re
    csrf = re.search(r'data-csrf="([^"]+)"', portal.get("/").text).group(1)
    assert portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9001, "runs": 40}]}).status_code == 200
    db.expire_all()
    ln = orchard.orders_of(db, 555, 5)[0].lines[0]
    assert (ln.runs, ln.copies) == (800, 1)                         # 40 asked: one whole 800-run copy



def test_members_take_settled_orders_off_their_history(portal, db, monkeypatch):
    """Order History: one row per order, Select all, and Remove for delivered or declined
    orders. Only the member's view: the admin's Requests keep them."""
    from app.models.cherry import OrchardOrder
    from app.services import orchard
    _sign_in(portal, monkeypatch)
    page = portal.get("/").text
    csrf = re.search(r'data-csrf="([^"]+)"', page).group(1)
    for _ in range(3):
        assert portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9001, "runs": 1}]}).status_code == 200
    db.expire_all()
    a, b, c = sorted(o.id for o in db.query(OrchardOrder))
    db.get(OrchardOrder, a).status, db.get(OrchardOrder, b).status = "declined", "delivered"
    db.commit()
    hist = portal.get("/orders").text
    assert 'id="or-all"' in hist and ">Remove <b" in hist and hist.count('class="or-pick"') == 2
    other = OrchardOrder(character_id=999, name="Someone Else", status="declined")
    db.add(other); db.commit()
    portal.post("/orders/hide", data={"csrf": csrf, "id": [str(a), str(c), str(other.id)]})
    db.expire_all()
    assert db.get(OrchardOrder, a).member_hidden and not db.get(OrchardOrder, c).member_hidden     # pending stays
    assert not db.get(OrchardOrder, other.id).member_hidden                                         # not theirs
    hist = portal.get("/orders").text
    assert f"#{a}<" not in hist and f"#{b}<" in hist and orchard.counts_of(db, 555).get("declined", 0) == 0
    assert a in {o.id for o in orchard.requests(db)}                                                # you still see it
    portal.post("/orders/hide", data={"csrf": "wrong", "id": [str(b)]})
    db.expire_all()
    assert not db.get(OrchardOrder, b).member_hidden


def test_beta_badge_only_on_a_beta_build(portal, client, monkeypatch):
    """BETA shows on the Orchard bar and the app's sidebar only when the image is a beta build."""
    from app.web.templating import templates
    _sign_in(portal, monkeypatch)
    assert 'class="beta-badge"' not in portal.get("/").text and 'class="beta-badge"' not in client.get("/cherry").text
    monkeypatch.setitem(templates.env.globals, "IS_BETA", True)
    assert 'class="beta-badge"' in portal.get("/").text and 'class="beta-badge"' in client.get("/cherry").text


def test_a_closed_orchard_shows_the_closed_page_to_everyone_and_reopens_where_it_was(portal, db, monkeypatch):
    """Off on Orchard Users: sign-in and every page become the Closed page (the same logo, no
    button), actions are refused, and nobody is signed out."""
    from app.services import orchard
    _sign_in(portal, monkeypatch)
    assert 'id="or-list"' in portal.get("/").text
    orchard.set_closed(db, True)
    db.commit()
    for path in ("/", "/login", "/orders", "/stock"):
        page = portal.get(path, follow_redirects=False)
        assert page.status_code == 200 and "Closed for pruning" in page.text and "or-bomb" in page.text
        assert "/auth/start" not in page.text and 'id="or-list"' not in page.text
    assert portal.post("/order", json={}).status_code == 503 and portal.get("/auth/start", follow_redirects=False).status_code == 200
    assert portal.get("/healthz").json() == {"ok": True} and portal.get("/static/orchard/orchard.css").status_code == 200
    orchard.set_closed(db, False)
    db.commit()
    assert 'id="or-list"' in portal.get("/").text                                  # still signed in
    login = portal.get("/login", follow_redirects=False)
    assert login.status_code == 303                                                # (signed in: straight to the page)


def _tour(html):
    import json
    import re
    return json.loads(re.search(r'<script[^>]*id="or-tour-data">(.*?)</script>', html, re.S).group(1))


def test_a_new_member_gets_the_getting_started_tour_once(portal, db, monkeypatch):
    """First visit: the catalog page asks for the tour. Finishing or skipping is remembered
    with the member, so it never starts by itself again; the top bar can replay it."""
    from app.services import orchard
    _sign_in(portal, monkeypatch)
    page = portal.get("/").text
    cfg = _tour(page)
    assert cfg["tour"] == "shop" and cfg["auto"] is True and len(cfg["steps"]) == 6
    last = cfg["steps"][-1]                                                        # the cart opens itself for the last step
    assert last["at"] == ["#or-to", "#or-order"] and (last["open"], last["shown"], last["close"]) == ("#or-cart-open", "#or-drawer", "#or-cart-close")
    assert all(k in page for k in ('id="or-to"', 'id="or-order"', 'id="or-cart-open"', 'id="or-drawer"', 'id="or-cart-close"'))
    assert 'id="or-tour-open"' in page and "/static/orchard/tour.js" in page
    assert cfg["steps"][1]["at"] == ["#or-q", ".or-only"]                          # two things lit in one step
    s = cfg["steps"]
    assert s[0]["place"] == "top"                                                  # the first card sits where it is seen
    assert s[1]["text"] == "Search blueprint copies. Select Available only to hide items out of stock or disabled."
    assert "__Bulk Request__" in s[2]["text"] and s[3]["text"] == "Switch __Max Runs__ on or off to modify how you order copies."
    assert s[3]["arrows"] == [0] and s[4]["arrows"] is True                        # arrows to Max Run; to Add and the cart
    assert s[5]["text"] == "Leave default, or input your exact alt corporation name to receive the order.\nPress __Order Now__ to submit!"
    js = open("app/web/static/orchard/tour.js").read()
    assert "or-tour-prev" in js and ">Previous<" in js and "or-tour-arrow" in js   # every tour: a Previous button
    assert cfg["steps"][0]["text"] in ("Everything the corp has available.", "Everything the corp has available, and how many are in stock.")
    assert portal.post("/tour/done", json={"csrf": "nope", "tour": "shop"}).status_code == 403 and not orchard.toured(db, 555)
    assert portal.post("/tour/done", json={"csrf": cfg["csrf"], "tour": "shop"}).json() == {"ok": True}
    db.expire_all()
    assert orchard.toured(db, 555) and not orchard.toured(db, 556) and not orchard.toured(db, 555, "stock")
    assert _tour(portal.get("/").text)["auto"] is False
    assert 'id="or-tour-open"' not in portal.get("/orders").text                   # no tour on Order history
    assert '<span class="or-help"><button type="button" class="or-btn or-quiet" id="or-tour-open" aria-label="Getting started">' in page
    css = open("app/web/static/orchard/orchard-bar.css").read()
    assert "margin-left: calc(var(--or-help-w) - 34px)" in css and "position: absolute; top: 0; right: 0" in css   # widens left, into kept space


def test_an_officer_gets_the_stock_tour_once_on_their_first_visit(portal, db, monkeypatch):
    """The Stock page has its own tour, remembered apart from the catalog's, on the same engine."""
    from app.services import orchard
    _sign_in(portal, monkeypatch)
    orchard.set_role(db, 555, "officer")
    db.commit()
    page = portal.get("/stock").text
    cfg = _tour(page)
    assert cfg["tour"] == "stock" and cfg["auto"] is True and 'id="or-tour-open"' in page and "/static/orchard/tour.js" in page
    s = cfg["steps"]
    assert [x["title"] for x in s] == ["Stock at a glance", "Pick your view", "Search", "Settings, Alerts, History",
                                       "History, Report, Export", "Protect stock"]
    assert s[0]["place"] == "top" and s[0]["text"] == "View all blueprints in the library. Tags mark {out|Out}, {low|Low}, {warn|Warn}, or {attn|Attention}."
    assert s[3]["show"] == ["*:has(> [data-dock=cherry-set]) => dock-out"]          # the tabs are held out, not tucked away
    assert ".dock-tabs.dock-out" in open("app/web/static/dock.css").read()
    assert s[3]["place"] == "right" and s[3]["arrows"] is True and "cherry-set" in s[3]["at"][0] and "cherry-hist" in s[3]["at"][0]   # the whole drawer
    assert s[5]["at"][0] == "summary .ch-markcat >> summary .ch-eye" and s[5]["show"] == [".ch-tile .ch-mark", ".ch-tile .ch-eye"]
    assert 'class="dock-tab" data-dock="cherry-set"' in page and "ch-markcat" in page and "ch-eye" in page
    for sel in ('id="ch-wrap"', 'data-size="squish"', 'data-filter="low"', 'id="ch-exact"', 'data-dock="cherry-alerts"',
                'data-dock="cherry-hist"', 'id="rep-open"', 'id="exp-open"'):
        assert sel in page                                                         # what the steps point at is on the page
    assert portal.post("/tour/done", json={"csrf": cfg["csrf"], "tour": "stock"}).json() == {"ok": True}
    db.expire_all()
    assert orchard.toured(db, 555, "stock") and not orchard.toured(db, 555)
    assert _tour(portal.get("/stock").text)["auto"] is False and _tour(portal.get("/").text)["auto"] is True


def test_a_max_exception_sells_single_runs_and_whole_copies_on_max_run(portal, db, monkeypatch):
    """'Capital Core Temperature = 1, max 40': every row starts at 1 and steps by 1, each run is a
    1-run copy off the stock; a Max Run order (40) is one whole 40-run copy."""
    import re
    from app.services import orchard as o
    o.save_rules(db, "Capital Core Temperature = 1, max 40")
    db.commit()
    assert o.rules_text(db) == "Capital Core Temperature = 1, max 40"
    rls = o.rules(db)
    assert o.step_of("Capital Core Temperature Regulator", o.MISC, rls, 40) == (1, 0, 40)
    assert o.step_of("Core Temperature Regulator", o.MISC, rls, 40) == (40, 0, 0)              # only the named one
    assert [o.copies_of(n, 1, 0, 40) for n in (1, 4, 39, 40, 44, 80)] == [1, 4, 39, 1, 5, 2]
    assert o.round_up(4, 1, 0, 40) == 4
    assert o.step_of("Capital Core Temperature Regulator", o.ADV, rls, 40) == (40, 0, 0)      # advanced: the game, always
    _sign_in(portal, monkeypatch)
    page = portal.get("/").text
    row = re.search(r'<tr data-id="9003"[^>]*>', page).group(0)
    assert 'data-step="1"' in row and 'data-full="40"' in row
    csrf = re.search(r'data-csrf="([^"]+)"', page).group(1)
    assert portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9003, "runs": 4}]}).status_code == 200
    assert portal.post("/order", json={"csrf": csrf, "lines": [{"id": 9003, "runs": 40}]}).status_code == 200
    db.expire_all()
    got = sorted((ln.runs, ln.copies) for od in o.orders_of(db, 555, 5) for ln in od.lines)
    assert got == [(4, 4), (40, 1)]


def test_long_orders_show_three_lines_and_fold_the_rest(portal, db, monkeypatch):
    """Order History: an order with more than 4 blueprints shows its first 3 and a "+N more"
    button; 4 or fewer are shown whole."""
    from app.models.cherry import OrchardOrder, OrchardOrderLine
    _sign_in(portal, monkeypatch)
    big = OrchardOrder(character_id=555, name="Me", status="delivered")
    big.lines = [OrchardOrderLine(type_id=9000 + i, name=f"Part {i}", asked=1, runs=1, copies=1) for i in range(8)]
    small = OrchardOrder(character_id=555, name="Me", status="delivered")
    small.lines = [OrchardOrderLine(type_id=9000 + i, name=f"Bit {i}", asked=1, runs=1, copies=1) for i in range(4)]
    db.add_all([big, small]); db.commit()
    hist = portal.get("/orders").text
    assert hist.count('class="or-x"') == 5 and '>+5 more</button>' in hist and hist.count('class="or-more"') == 1
    assert 'type="button" class="or-more"' in hist                     # inside the Remove form: never submits it


def test_long_pending_requests_get_boxes_to_cross_blueprints_off(client, db):
    """On the Requests tab: a pending request of three blueprints or more has a box per line,
    kept only while the tab is open (nothing is posted or saved). Shorter requests and ones
    that are no longer pending have none."""
    from app.models.cherry import OrchardOrder, OrchardOrderLine
    _world(db)

    def order(status, n):
        o = OrchardOrder(character_id=555, name="Mate One", status=status)
        o.lines = [OrchardOrderLine(type_id=9001 + i, name=f"Part {i}", asked=1, runs=1, copies=1) for i in range(n)]
        db.add(o)
        db.flush()
        return o.id
    long_, short, done = order("pending", 3), order("pending", 2), order("delivered", 5)
    db.commit()
    page = client.get("/cherry?tab=requests").text
    assert page.count('class="ch-req-tk"') == 3 and page.count('class="hv-pill ch-req-cnt" hidden') == 1
    assert f'<td class="ch-req-bp" data-order="{long_}">' in page
    assert f'data-order="{short}"' not in page and f'data-order="{done}"' not in page
    # delivered: three blueprints shown, the rest behind a button
    assert page.count('class="ch-req-row ch-rq-x"') == 2 and 'class="ore-chip ch-rq-more" data-more="+2 more"' in page
    assert "sessionStorage.getItem(KEY)" in page and "'cherry.rq.done'" in page


def test_the_copying_reminder_shows_once_a_month_until_acknowledged(portal, db, monkeypatch):
    """The shop shows the copying reminder once per calendar month, to new members too: it
    stays until the member presses its button, and comes back the month after. On a first
    visit the getting-started tour waits for it, then starts."""
    from datetime import datetime, timezone
    from app.models.manufacturing import SdeType
    from app.services import orchard
    for tid, name in ((23912, "Thanatos Blueprint"), (11568, "Avatar Blueprint"), (5, "Thanatos")):
        db.merge(SdeType(type_id=tid, name=name, group_id=1, category_id=9, published=True))
    db.commit()
    _sign_in(portal, monkeypatch)
    first = portal.get("/").text
    # a first visit has both: the reminder on top, and the tour waiting for it to be acknowledged
    assert 'id="or-reminder"' in first and '"auto": true' in first.replace("&#34;", '"')
    assert "rem.addEventListener('close'" in open("app/web/static/orchard/tour.js").read()
    csrf = re.search(r'data-csrf="([^"]+)"', first).group(1)
    portal.post("/tour/done", json={"csrf": csrf, "tour": "shop"})
    page = portal.get("/").text
    assert 'id="or-reminder"' in page and "We need your help" in page and "/static/orchard/reminder.js" in page
    assert 'id="or-rem-ok" disabled>Acknowledge</button>' in page and "New to copying?" in page and "It copies while you sleep" in page
    assert "reimburs" not in page and "Costs are covered" not in page and page.split('id="or-reminder"')[1].split("</dialog>")[0].count("<li") == 3      # three points, no numbers   # greyed out at first
    assert "WAIT = 4000" in open("app/web/static/orchard/reminder.js").read()
    # its picture: the game's original and copy pictures of a capital hull, picked in the page among the ones the game data knows
    assert orchard.reminder_hulls(db) == [{"id": 23912, "name": "Thanatos"}, {"id": 11568, "name": "Avatar"}]
    assert "&#34;name&#34;: &#34;Thanatos&#34;" in page and ">Original</b>" in page and ">Copy</b>" in page
    js = open("app/web/static/orchard/reminder.js").read()
    assert "Math.random()" in js and "'bpc'" in js and "'bp'" in js and "'+1'" in js
    assert len(orchard.REMINDER_HULLS) == 20
    assert 'id="or-reminder"' in portal.get("/").text                    # not acknowledged: still there
    assert portal.post("/reminder/ack", json={"csrf": "bad"}).status_code == 403
    assert portal.post("/reminder/ack", json={"csrf": csrf}).json() == {"ok": True}
    assert 'id="or-reminder"' not in portal.get("/").text
    assert 'id="or-reminder"' in portal.get("/?remind=1").text                  # to look at it again
    db.expire_all()
    now = datetime.now(timezone.utc)
    assert not orchard.reminder_due(db, 555, now)
    assert orchard.reminder_due(db, 555, now.replace(year=now.year + 1))        # another month: due again
    assert orchard.reminder_due(db, 556, now)                                   # someone else: their own


def test_copiers_sets_copies_made_against_copies_requested(client, db):
    """The Copiers tab: per character, the copies their copying jobs made for the blueprint
    holders' corporation against the copies they requested. Finished jobs stay counted, a
    cancelled one leaves, another corporation's jobs and declined requests are not counted."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import CherryCopyJob, CherryCopyLog, EntityName
    from app.models.cherry import OrchardOrder, OrchardOrderLine
    from app.services import industry, orchard
    _world(db)
    now = utcnow()

    def job(jid, who, runs, status="active", days_ago=1):
        at = (now - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")
        return {"job_id": jid, "installer_id": who, "activity_id": 5, "blueprint_type_id": 9001, "blueprint_id": jid,
                "runs": runs, "licensed_runs": 40, "status": status, "start_date": at, "end_date": at}
    rows = [job(1, 700, 12), job(2, 700, 8, "delivered", 20), job(3, 701, 1, "delivered", 5), job(4, 701, 30, "cancelled"),
            job(5, 700, 50, "delivered", 60), {**job(6, 700, 99), "activity_id": 1}]
    assert industry._replace_copy_jobs(db, CORP, rows) == 1               # running now: one
    industry._replace_copy_jobs(db, 777, [job(9, 702, 500)])              # some other corporation
    db.add_all([EntityName(entity_id=700, name="Busy Copier", category="character"),
                EntityName(entity_id=701, name="One Copy", category="character")])
    for who, name, copies, status in ((701, "One Copy", 40, "delivered"), (701, "One Copy", 7, "declined"), (703, "Only Asks", 3, "pending")):
        o = OrchardOrder(character_id=who, name=name, status=status)
        o.lines = [OrchardOrderLine(type_id=9001, name="Genetic Lock Preserver", asked=1, runs=1, copies=copies)]
        db.add(o)
    db.commit()
    assert db.query(CherryCopyJob).filter_by(corporation_id=CORP).count() == 1
    assert {j.job_id for j in db.query(CherryCopyLog).filter_by(corporation_id=CORP)} == {1, 2, 3, 5}
    got = {r["name"]: (r["jobs"], r["made"], r["orders"], r["asked"], r["balance"]) for r in orchard.copiers(db, 30)}
    assert got == {"One Copy": (1, 1, 1, 40, -39), "Only Asks": (0, 0, 1, 3, -3), "Busy Copier": (2, 20, 0, 0, 20)}
    assert [r["name"] for r in orchard.copiers(db, 30)] == ["One Copy", "Only Asks", "Busy Copier"]      # biggest takers first
    assert {r["name"]: r["made"] for r in orchard.copiers(db, 0)}["Busy Copier"] == 70                  # everything kept
    # a job cancelled later leaves the log
    industry._replace_copy_jobs(db, CORP, [job(1, 700, 12, "cancelled")])
    db.commit()
    assert {r["name"]: r["made"] for r in orchard.copiers(db, 30)}["Busy Copier"] == 8
    page = client.get("/cherry?tab=copiers").text
    assert "One Copy" in page and 'data-v="-39"' in page and ">-39<" in page and "Made − requested" in page
    assert 'href="/cherry?tab=copiers&days=90"' in page and 'href="/cherry?tab=copiers"' in client.get("/cherry").text


def test_contract_to_can_be_a_character(client, db, monkeypatch):
    """A name that is a character is found too, not only a corporation: no "?" beside it, and a
    contract to that character fills the order. An order saved before is looked up at the next
    sync; the "?" is only for a name EVE says it does not know."""
    import asyncio
    from datetime import timedelta
    from app.db import utcnow
    from app.esi import client as esi
    from app.models import CherryContract, CherryContractItem, OrchardOrder, OrchardOrderLine
    from app.services import orchard
    known = {"Mate Alt": {"characters": [{"id": 95000123, "name": "Mate Alt"}]}, "Mate Corp": {"corporations": [{"id": 98000123, "name": "Mate Corp"}]}}
    asked = []

    async def post(path, body, **kw):
        asked.append(body[0])
        if body[0] == "Down":
            raise esi.EsiError("no answer")
        return known.get(body[0], {})
    monkeypatch.setattr(esi, "post", post)
    for n, name in enumerate(("Mate Alt", "Mate Corp", "Nobody Atall", "Down")):
        db.add(OrchardOrder(character_id=500 + n, name=f"Mate {n}", contract_to=name, created_at=utcnow() - timedelta(minutes=5),
                            lines=[OrchardOrderLine(type_id=9002, name="Thing", runs=1, copies=2, asked=2)]))
    db.commit()
    assert client.get("/cherry?tab=requests").text.count("Name not found in EVE") == 0           # none checked yet: no claim made
    assert asyncio.run(orchard.settle_names()) == 3
    db.expire_all()
    assert {o.contract_to: o.contract_to_id for o in db.scalars(select(OrchardOrder))} == \
        {"Mate Alt": 95000123, "Mate Corp": 98000123, "Nobody Atall": 0, "Down": None}
    assert client.get("/cherry?tab=requests").text.count("Name not found in EVE") == 1
    asked.clear()
    asyncio.run(orchard.settle_names())
    assert asked == ["Down"]                                                                        # only what was never answered
    c = CherryContract(contract_id=78, status="outstanding", date_issued=utcnow(), assignee_id=95000123, relevant=True)
    c.items = [CherryContractItem(type_id=9002, quantity=2, kind="bpc")]
    db.add(c)
    db.commit()
    assert orchard.auto_fill(db) == 1
    assert db.scalars(select(OrchardOrder).where(OrchardOrder.contract_id == 78)).one().contract_to == "Mate Alt"

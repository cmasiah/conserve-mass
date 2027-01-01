"""The planet scan sheet: reading it, what unused planets could make, free slots, and the map."""
import json
from datetime import timedelta

import httpx
import pytest

from app.db import utcnow
from app.models import CharacterSkill, EntityName, MapGate, MapSystem, MarketPrice, PiColony, PiScan, SdeGroup, SdePlanet, SdeType, Setting
from app.services import jump, pi, pi_scan
from tests.test_assets import client  # noqa: F401
from tests.test_blueprints_esi import ALL_SCOPES, _add_char
from tests.test_market import MORE, PILOT
from tests.test_planets_pi import _ecu, _factories, _types

HUB, NEAR, FAR = 30_900_001, 30_900_002, 30_900_003
SHEET, REAL = "S" * 30, httpx.Client
LINK = f"https://docs.google.com/spreadsheets/d/{SHEET}/edit?gid=77#gid=77"
# Like the real thing: merged rows above the headings, a note that runs into one of them, pairs of
# columns with only the first filled, more columns after a gap, and a last row that is no planet.
CSV = '''"","Constellation ","System ","Planet ","Type ","Radius [km] ","POCO Tax Rate [%] ","POCO Owner ","Long note
over lines Aqueous Liquids ","Water ","Base Metals ","Reactive Metals ","Ionic Solutions ","Electrolytes ","Noble Gas ","Oxygen ","Suspended Plasma ","Plasmoids ","","Coolant "
"max ->","","","","","","","","90","","80","","75","","70","","60","","",""
"","ONE","QZ-09","1","Storm","6,770","3","ABC","71","","40","","66","","62","","","","","66"
"","ONE","QZ-09","2","Gas","61,770","1","ABC","20","","10","","30","","35","","","","","30"
"","ONE","QZ-10","1","Storm","1,770","1","ABC","10","","12","","50","","50","","9","","","50"
"","ONE","QZ-10","1","Storm","1,770","1","ABC","99","","99","","99","","99","","99","","","50"
"","ONE","QZ-99","4","Ice","1,770","1","ABC","10","","","","","","50","","","","",""
"","ONE","QZ-10","","Storm","1,770","1","ABC","10","","12","","50","","50","","9","","","50"
"#Reference","FormulaOnly","","","","","","","","","","","","","","","","","",""
'''


def _world(db, colonies=True):
    jump._ADJ.clear()
    for sid, n, x in ((HUB, "QZ-08", 0), (NEAR, "QZ-09", 1), (FAR, "QZ-10", 2)):
        db.add(MapSystem(system_id=sid, name=n, constellation_id=1, region_id=1, region_name="Test", security=-.4, x=x * jump.LY_M, y=0, z=0, sx=x * jump.LY_M, sy=0))
    for a, b in ((HUB, NEAR), (NEAR, HUB), (NEAR, FAR), (FAR, NEAR)):
        db.add(MapGate(from_id=a, to_id=b))
    _types(db)
    for g, n in ((89, "Raw"), (90, "Basic Commodities - Tier 1"), (91, "Refined Commodities - Tier 2")):
        db.add(SdeGroup(group_id=g, name=n, category_id=43))
    names = {100: "Ionic Solutions", 101: "Noble Gas", 200: "Electrolytes", 201: "Oxygen", 300: "Coolant"}
    for t, n in names.items():
        row = db.get(SdeType, t) or SdeType(type_id=t, volume=.38)
        row.name, row.group_id = n, 91 if t == 300 else 90 if t >= 200 else 89
        db.add(row)
        db.merge(EntityName(entity_id=t, name=n, category="inventory_type"))
    for t, b in ((300, 10_000), (200, 400), (201, 500)):
        db.add(MarketPrice(type_id=t, jita_buy=b, jita_sell=b * 1.1, source="fuzzwork"))
    db.add(Setting(key="pi:sde", value=json.dumps({"schematics": {
        "1": {"name": "Electrolytes", "cycle": 1800, "out": 200, "qty": 20, "in": {"100": 3000}},
        "2": {"name": "Oxygen", "cycle": 1800, "out": 201, "qty": 20, "in": {"101": 3000}},
        "3": {"name": "Coolant", "cycle": 3600, "out": 300, "qty": 5, "in": {"200": 40, "201": 40}}}, "pins": {"1": ["launchpad", 10000], "2": ["storage", 12000]}})))
    _add_char(db, PILOT, "Ada Voss", ALL_SCOPES + MORE)
    db.add(EntityName(entity_id=2495, name="Interplanetary Consolidation", category="inventory_type"))
    db.add(CharacterSkill(character_id=PILOT, skill_id=2495, trained_level=1, active_level=1))      # two planets
    if colonies:
        now = utcnow()
        db.add(SdePlanet(planet_id=1, number=2, radius=5e6))
        db.add(PiColony(character_id=PILOT, planet_id=1, planet_type="gas", solar_system_id=NEAR, upgrade_level=5, num_pins=5, last_update=now - timedelta(hours=2),
                        pins=json.dumps([_ecu(now, 1, 100, -10, 60), _ecu(now, 2, 101, -10, 60), {"pin_id": 3, "type_id": 2, "contents": [{"type_id": 100, "amount": 600_000}]},
                                         *_factories(now, {1: 1, 2: 1, 3: 1})])))
    from app.services.hauling_v2 import pricing
    import dataclasses
    pricing.save_settings(db, dataclasses.replace(pricing.load_settings(db), home="QZ-08", hubs=()))
    db.commit()


def test_only_a_google_sheets_link_is_taken():
    assert pi_scan.link_ids(LINK) == (SHEET, "77")
    assert pi_scan.link_ids(f"https://docs.google.com/spreadsheets/u/0/d/{SHEET}/edit") == (SHEET, "0")
    for bad in ("", "http://docs.google.com/spreadsheets/d/" + SHEET, "https://docs.google.com.evil.test/spreadsheets/d/" + SHEET,
                "https://evil.test/spreadsheets/d/" + SHEET, "https://docs.google.com/document/d/" + SHEET, "https://x@evil.test/spreadsheets/d/" + SHEET):
        with pytest.raises(ValueError):
            pi_scan.link_ids(bad)


def test_the_sheet_is_read_by_its_headings():
    got = {(p["system"], p["number"]): p for p in pi_scan.parse(CSV)}
    assert set(got) == {("QZ-09", 1), ("QZ-09", 2), ("QZ-10", 1), ("QZ-99", 4)}                 # no heading, note, reference or half line
    p = got[("QZ-09", 1)]
    assert (p["kind"], p["tax"], p["owner"]) == ("storm", 3, "ABC")
    assert p["density"] == {"Aqueous Liquids": 71, "Base Metals": 40, "Ionic Solutions": 66, "Noble Gas": 62}
    assert got[("QZ-10", 1)]["density"]["Ionic Solutions"] == 50                                # the first of two lines for one planet
    for bad in ("", "a,b\n1,2", "System,Planet\nQZ-09,1", CSV.split("\n\"max")[0]):
        with pytest.raises(ValueError):
            pi_scan.parse(bad)


# The other layout: a tab a constellation, a block a system, with headings typed by hand.
BLOCKS = '''"","","Updated: ","","10/13/2024","","","",""
"","QZ-09","I - Storm","","II -Gas","","IV - III - Ice","","Barren",""
"","","Aqueous Liquids","71%","Aqueous Liquids","50%","Aqueous Liquids","80%","Aqueous Liquids","30%"
"","","Base Metals","40%","Base Metals","60%","Heavy Metals","20%","Base Metals","60%"
"","","Ionic Solutions","66%","Ionic Solutions","55%","Microorganisms","30%","Carbon Compounds","70%"
"","","Noble Gas","62%","Noble Gas","60%","Noble Gas","40%","Microorganisms","61%"
"","","Suspended Plasma","65%","Reactive Gas","20%","Planktic Colonies","9%","Noble Metals","44%"
"","","","","x","","","",""
"","QZ-10","I - Gas","","I - Storm","","III - Lava","","",""
"","","Aqueous Liquids","106%","Aqueous Liquids","20%","","","",""
"","","Ionic Solutions","5%","Ionic Solutions","50%","","","",""
'''


def test_planets_in_blocks_are_read_too():
    got = {(p["system"], p["number"]): p for p in pi_scan.blocks(BLOCKS)}
    assert {k: p["kind"] for k, p in got.items()} == {("QZ-09", 1): "storm", ("QZ-09", 2): "gas", ("QZ-09", 4): "ice", ("QZ-10", 1): "gas", ("QZ-10", 2): "storm"}
    assert got[("QZ-09", 1)]["density"] == {"Aqueous Liquids": 71, "Base Metals": 40, "Ionic Solutions": 66, "Noble Gas": 62, "Suspended Plasma": 65}
    assert got[("QZ-10", 1)]["density"]["Aqueous Liquids"] == 106 and got[("QZ-10", 1)]["tax"] is None
    assert pi_scan.blocks("a,b\n1,2") == [] and pi_scan.blocks(CSV) == []


VIEW = '<title>My &amp; planets - Google Drive</title>items.push({name: "One ", pageUrl: "https:\\/\\/docs.google.com\\/x?headers\\x3dtrue&gid=77", gid: "77",initialSheet: ("77" == gid)});items.push({name: "Notes", pageUrl: "x", gid: "78",a});items.push({name: "Two", pageUrl: "x", gid: "79",a});'


def _google(monkeypatch, tabs, view=None):
    seen = []

    def answer(req):
        seen.append((req.url.host, req.url.params.get("gid")))
        if req.url.path.endswith("/htmlview"):
            return view or httpx.Response(200, headers={"content-type": "text/html"}, text=VIEW)
        got = tabs[req.url.params["gid"]]
        return got if isinstance(got, httpx.Response) else httpx.Response(200, headers={"content-type": "text/csv; charset=utf-8"}, text=got)
    monkeypatch.setattr(pi_scan.httpx, "Client", lambda **k: REAL(transport=httpx.MockTransport(answer), **k))
    return seen


def test_a_list_is_one_tab_and_blocks_are_every_tab(monkeypatch):
    seen = _google(monkeypatch, {"77": CSV})
    title, planets = pi_scan.read(SHEET, "77")
    assert title == "My & planets" and len(planets) == 4 and [g for _h, g in seen] == [None, "77"]
    seen = _google(monkeypatch, {"77": BLOCKS, "78": "a,b", "79": BLOCKS.replace("QZ-09", "QZ-11")})
    _t, planets = pi_scan.read(SHEET, "77")
    assert sorted({p["system"] for p in planets}) == ["QZ-09", "QZ-10", "QZ-11"] and len(planets) == 8 and [g for _h, g in seen] == [None, "77", "78", "79"]
    _google(monkeypatch, {"77": "a,b", "78": "a,b", "79": "a,b"})
    with pytest.raises(ValueError, match="No planets"):
        pi_scan.read(SHEET, "77")


def test_reading_stays_with_google_and_says_when_the_sheet_is_private(monkeypatch):
    seen = _google(monkeypatch, {}, httpx.Response(302, headers={"location": "https://accounts.google.com/login"}))
    with pytest.raises(ValueError, match="share"):
        pi_scan.read(SHEET, "77")
    assert {h for h, _g in seen} == {"docs.google.com"}                                         # never followed elsewhere
    _google(monkeypatch, {"77": httpx.Response(200, headers={"content-type": "text/html"}, text="<html>")})
    with pytest.raises(ValueError, match="shared"):
        pi_scan.read(SHEET, "77")
    monkeypatch.setattr(pi_scan, "MAX_BYTES", 10)
    _google(monkeypatch, {"77": CSV})
    with pytest.raises(ValueError, match="big"):
        pi_scan.read(SHEET, "77")


def test_two_sheets_fill_each_other_in(client, db):  # noqa: F811
    _world(db)
    now, other = utcnow(), "T" * 30
    pi_scan.store(db, other, "1", "Blocks", pi_scan.blocks(BLOCKS.replace('"Ionic Solutions","66%"', '"Ionic Solutions","60%"')), now)
    pi_scan.store(db, SHEET, "77", "List", pi_scan.parse(CSV), now)
    db.flush()
    p = pi_scan.scans(db)[(NEAR, 1)]
    assert p["tax"] == 3 and p["density"]["Ionic Solutions"] == 66 and p["density"]["Suspended Plasma"] == 65      # the one with the tax; the raw it lacks from the other
    assert (NEAR, 4) in pi_scan.scans(db)                                                                          # only on one of them
    assert pi_scan.agreement(db) == {"planets": 5, "both": 3, "off": 3}
    pi_scan.store(db, other, "1", "Blocks", pi_scan.blocks(BLOCKS), now)                                           # read again: replaced, not doubled
    db.commit()
    assert [x["title"] for x in pi_scan.status(db)] == ["Blocks", "List"] and pi_scan.agreement(db)["off"] == 2
    page = client.get("/industry/pi?view=find").text
    assert ">Blocks</td>" in page and "On both <b>3</b>" in page and "Read all again" in page
    client.post("/industry/pi/scan", data={"csrf": page.split('name="csrf" value="')[1].split('"')[0], "drop": other})
    db.expire_all()
    assert [x["title"] for x in pi_scan.status(db)] == ["List"] and pi_scan.agreement(db) is None and db.query(PiScan).count() == 3


def test_heads_are_split_so_both_raws_come_in_evenly():
    digs = [{"id": 1, "name": "Coolant", "tier": 2, "raws": ["A", "B"], "price": 10_000}, {"id": 2, "name": "Oxygen", "tier": 1, "raws": ["A"], "price": 500},
            {"id": 3, "name": "No price", "tier": 1, "raws": ["B"], "price": 0}, {"id": 4, "name": "Not here", "tier": 1, "raws": ["C"], "price": 9}]
    got = {o["name"]: o for o in pi_scan.offers({"A": 60, "B": 30}, digs, 24, 12, 3)}
    assert set(got) == {"Coolant", "Oxygen", "No price"}
    # 4 heads on the 60 and 8 on the 30 pull 5,760 of each: 38.4 P1, 4.8 P2 an hour
    assert got["Coolant"]["units"] == pytest.approx(4.8 * 24) and got["Coolant"]["net"] == pytest.approx(115.2 * (10_000 - 216))
    assert got["Oxygen"]["units"] == pytest.approx(24 * 60 * 12 / 150 * 24)
    assert got["No price"]["net"] is None and list(got)[-1] == "No price"
    assert pi_scan.offers({"A": 500, "B": 500}, digs, 24, 12, 3)[0]["units"] <= 240 * 24         # no more than the factories make


def test_the_tax_comes_from_the_sheet_until_you_or_the_wallet_say_otherwise():
    assert pi.tax_rate({}, 1, 2, 3.0) == (3.0, "sheet")
    assert pi.tax_rate({"seen": {"9": 1}}, 1, 2, 3.0) == (3.0, "sheet")
    assert pi.tax_rate({"seen": {"1": 1}}, 1, 2, 3.0) == (1.0, "wallet")
    assert pi.tax_rate({"set": {"2": 4}, "seen": {"1": 1}}, 1, 2, 3.0) == (4.0, "set")
    assert pi.tax_rate({"seen": {"9": 1}}, 1, 2) == (1.0, "assumed")


def test_read_find_and_map(client, db, monkeypatch):  # noqa: F811
    _world(db)
    page = client.get("/industry/pi?view=find").text
    assert "none read yet" in page and "Google Sheets link" in page
    csrf = page.split('name="csrf" value="')[1].split('"')[0]
    monkeypatch.setattr(pi_scan, "read", lambda sheet, gid: ("List", pi_scan.parse(CSV if (sheet, gid) == (SHEET, "77") else "")))
    bad = client.post("/industry/pi/scan", data={"csrf": csrf, "link": "https://evil.test/x"})
    assert "not a Google Sheets link" in bad.text and db.query(PiScan).count() == 0
    assert client.post("/industry/pi/scan", data={"csrf": "no", "link": LINK}).status_code in (400, 403)
    page = client.post("/industry/pi/scan", data={"csrf": csrf, "link": LINK}).text
    db.expire_all()
    assert db.query(PiScan).count() == 3 and pi_scan.status(db)[0]["unknown"] == 1                 # QZ-99 is on no map
    table = page[page.index('id="pi-find"'):]
    assert "QZ-09 I<" in table and "QZ-10 I<" in table and "QZ-09 II<" not in table            # the planet in use is not on offer
    assert ">Coolant</span>" in table and "Ionic Solutions <b>66</b>" in table and ">3%</td>" in table
    # one free slot, and a planet within a jump of the one in use
    plan = page[page.index("Free slots"):page.index("Unused planets")]
    assert "Ada Voss" in plan and "QZ-09 I<" in plan and "QZ-10" not in plan and "1 open" in plan
    assert "QZ-10 I<" not in client.get("/industry/pi?view=find&within=1").text
    only = client.get("/industry/pi?view=find&make=201").text
    assert ">Oxygen</span>" in only[only.index('id="pi-find"'):] and ">Coolant</span>" not in only[only.index('id="pi-find"'):]
    # your own planet has the sheet's tax now
    assert pi.colonies(db, utcnow())[PILOT][0]["tax"] == 1 and pi.colonies(db, utcnow())[PILOT][0]["tax_from"] == "sheet"
    html = client.get("/industry/pi?view=map").text
    chart = json.loads(html.split('id="pm-data">')[1].split("</script>")[0])
    by = {n["n"]: n for n in chart["nodes"]}
    assert set(by) == {"QZ-08", "QZ-09", "QZ-10"} and chart["nodes"][chart["hub"]]["n"] == "QZ-08" and len(chart["gates"]) == 2 and chart["flat"]
    assert [p["n"] for p in by["QZ-09"]["own"]] == ["QZ-09 II"] and by["QZ-09"]["own"][0]["f"] > 0 and by["QZ-09"]["own"][0]["s"] == "e"
    assert [p["n"] for p in by["QZ-09"]["free"]] == ["I"] and by["QZ-10"]["j"] == 2 and "Ionic Solutions 66" in by["QZ-09"]["free"][0]["x"]
    # read again without a link; a failed read keeps what was there
    monkeypatch.setattr(pi_scan, "read", lambda *_a: ("List", pi_scan.parse("nothing")))
    client.post("/industry/pi/scan", data={"csrf": csrf})
    db.expire_all()
    assert db.query(PiScan).count() == 3


def test_a_build_shortage_comes_before_isk_and_nobody_shares_a_planet(client, db):  # noqa: F811
    _world(db, colonies=False)
    pi_scan.store(db, SHEET, "77", "List", pi_scan.parse(CSV), utcnow())
    db.commit()
    digs = [{"id": 300, "name": "Coolant", "tier": 2, "raws": ["Ionic Solutions", "Noble Gas"], "price": 10_000},
            {"id": 201, "name": "Oxygen", "tier": 1, "raws": ["Noble Gas"], "price": 1}]
    spots = pi_scan.free(db, pi_scan.scans(db), [], jump.gate_distances(db, HUB), digs, 24, 14)

    class Who:
        def __init__(self, i):
            self.character_id, self.name = i, f"Pilot {i}"
    pilots = [{"character": Who(i), "colonies": [], "ready": {"planets": 2}, "deluge": {"can_fly": True}} for i in (1, 2)]
    got = pi_scan.plan(pilots, spots, [201], 5)
    picks = [(p["spot"]["called"], p["make"]["name"], p["why"]) for r in got for p in r["picks"]]
    assert [(r["system"], len(r["picks"])) for r in got] == [("QZ-09", 2), ("QZ-10", 1)]         # one system a pilot: room for both slots first
    assert all({p["spot"]["system"] for p in r["picks"]} == {r["system"]} for r in got)
    assert len(picks) == 3 and len({c for c, _m, _w in picks}) == 3 and [m for _c, m, w in picks if w] == ["Oxygen"]
    assert pi_scan.plan(pilots, spots, [], 0) == []                                          # nothing that close


def test_a_pilot_with_planets_stays_in_their_system(client, db):  # noqa: F811
    _world(db)
    pi_scan.store(db, SHEET, "77", "List", pi_scan.parse(CSV), utcnow())
    db.commit()
    csv = CSV.replace('"QZ-09","1"', '"QZ-10","7"')                                              # nothing unused in QZ-09 any more
    for text, picks in ((CSV, ["QZ-09 I"]), (csv, [])):
        pi_scan.store(db, SHEET, "77", "List", pi_scan.parse(text), utcnow())
        db.commit()
        page = client.get("/industry/pi?view=find").text
        part = page[page.index("Free slots"):page.index("Unused planets")]
        assert [c in part for c in ("QZ-09 I<", "QZ-10 I<", "No unused planet left there")] == [bool(picks), False, not picks]


def test_every_planetary_good_carries_its_level(client, db):  # noqa: F811
    from app.web import templating
    _world(db)
    templating._LEVELS.update(at=None, map={})
    try:
        page = client.get("/industry/pi?view=run").text
        assert json.loads(page.split('id="pi-levels">')[1].split("</script>")[0]) == {"Ionic Solutions": 0, "Noble Gas": 0, "Electrolytes": 1, "Oxygen": 1, "Coolant": 2}
        assert "pi-levels.js" in page
        assert "pi-levels.js" in client.get("/").text                                            # every page, not the planets alone
    finally:
        templating._LEVELS.update(at=None, map={})


def test_your_own_yields_set_the_estimate(client, db):  # noqa: F811
    _world(db)
    pi_scan.store(db, SHEET, "77", "List", pi_scan.parse(CSV), utcnow())
    db.commit()
    c = pi.colonies(db, utcnow())[PILOT][0]
    k, heads, n = pi_scan.per_head([c], pi_scan.scans(db), 4)
    assert n == 0 and k == pytest.approx(pi_scan.PER_HEAD) and heads == c["heads"]               # two extractors: too few to go by
    k, _h, n = pi_scan.per_head([c, c], pi_scan.scans(db), 4)
    each = {e["product"]: e["heads"] for e in c["extractors"]}
    from app.services import pi_page
    own = sorted(a["gives"] / each[a["name"]] / {"Ionic Solutions": 30, "Noble Gas": 35}[a["name"]] for a in pi_page.advice(c, 4))
    assert n == 4 and k == pytest.approx(own[-1])

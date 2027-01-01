"""Planets > Compare, the command center check, templates, and what builds need: by hand-checkable numbers."""
import json

from tests.test_assets import client  # noqa: F401
from app.services import pi_compare as cmp, pi_fit

WATER, ELEC, COOL, RAW1, RAW2, ROB, MAIN = 200, 201, 300, 100, 101, 400, 500
NAMES = {RAW1: "Aqueous Liquids", RAW2: "Ionic Solutions", WATER: "Water", ELEC: "Electrolytes", COOL: "Coolant", ROB: "Robotics", MAIN: "Mainframe"}
SCH = {1: {"name": "Water", "cycle": 1800, "out": WATER, "qty": 20, "in": {RAW1: 3000}}, 2: {"name": "Electrolytes", "cycle": 1800, "out": ELEC, "qty": 20, "in": {RAW2: 3000}},
       3: {"name": "Coolant", "cycle": 3600, "out": COOL, "qty": 5, "in": {WATER: 40, ELEC: 40}}, 4: {"name": "Robotics", "cycle": 3600, "out": ROB, "qty": 3, "in": {COOL: 10}},
       5: {"name": "Mainframe", "cycle": 3600, "out": MAIN, "qty": 1, "in": {ROB: 6}}}
TIERS = {RAW1: 0, RAW2: 0, WATER: 1, ELEC: 1, COOL: 2, ROB: 3, MAIN: 4}
VOL = {WATER: .19, ELEC: .19, COOL: .75, ROB: 3, MAIN: 50}
PRICE = {WATER: 400.0, ELEC: 450.0, COOL: 11_000.0, ROB: 80_000.0, MAIN: 1_500_000.0}


def lines(days=4, raw=24_000, price=PRICE, tax=5):
    return {(x["id"], x["how"]): x for x in cmp.rows(SCH, NAMES, TIERS, VOL, price, tax, days, raw)}


def test_a_link_costs_what_ccps_figures_give():
    assert pi_fit.link_load(10) == (17, 12) and pi_fit.link_load(10, 5) == (92, 29)
    assert round(pi_fit.km_between([1.0, 0.5], [1.01, 0.5], 5000)) == 50                      # a hundredth of a radian on 5,000 km


def test_what_a_colony_uses_of_its_command_center_and_what_still_fits():
    """Two extractors of four heads, a storage, a pad, four basic and two advanced factories."""
    pins = [{"pin_id": 1, "type_id": 1, "at": [1.0, 1.0]}, {"pin_id": 2, "type_id": 2, "heads": 4, "at": [1.0, 1.0]}, {"pin_id": 3, "type_id": 2, "heads": 4, "at": [1.0, 1.0]},
            {"pin_id": 4, "type_id": 3, "at": [1.0, 1.0]}, {"pin_id": 5, "type_id": 4, "at": [1.0, 1.0]}]
    pins += [{"pin_id": 10 + i, "type_id": 5 if i < 4 else 6, "at": [1.0, 1.0]} for i in range(6)]
    kinds = {1: "command", 2: "extractor", 3: "storage", 4: "launchpad", 5: "basic", 6: "advanced"}
    links = [[5, p["pin_id"], 0] for p in pins if p["pin_id"] not in (1, 5)]                  # nine links of no length: 15 and 10 each
    f = pi_fit.load(pins, links, 5, 5e6, kinds, {})
    cpu = 2 * (400 + 440) + 500 + 3600 + 4 * 200 + 2 * 500 + 9 * 15
    pg = 2 * (2600 + 2200) + 700 + 700 + 4 * 800 + 2 * 700 + 9 * 10
    assert (f["cpu"], f["pg"], f["cpu_max"], f["pg_max"]) == (cpu, pg, 25_415, 19_000)
    assert f["room"] == {"basic": (19_000 - pg) // 812, "advanced": (19_000 - pg) // 712, "heads": (19_000 - pg) // 550}
    assert pi_fit.load(pins, links, 5, None, kinds, {}) is None                               # the planet's size is not known
    assert pi_fit.load(pins, links, 5, 5e6, {**kinds, 6: "other"}, {}) is None                # nor is one of its structures
    assert pi_fit.load(pins, links, 5, 5e6, kinds, {4: (3700, 800)})["cpu"] == cpu + 100      # CCP's own figures go first


def test_a_factory_planet_holds_fewer_factories_the_longer_you_stay_away():
    got = [pi_fit.factories(2, 15.2, d) for d in (1, 3, 4, 7)]
    assert [n for n, _s in got] == sorted((n for n, _s in got), reverse=True) and got[0][0] > got[-1][0] > 0
    for (n, stores), d in zip(got, (1, 3, 4, 7)):
        assert 10_000 + 12_000 * stores >= 15.2 * n * 24 * d                                  # all it takes fits


def test_what_a_planet_earns_a_day_each_way():
    x = lines()
    water, dug, made = x[(WATER, "dug")], x[(COOL, "dug")], x[(COOL, "factory")]
    assert water["units"] == 24_000 / 150 * 24 == 3840 and water["net"] == 3840 * 400 - 3840 * 20
    assert dug["units"] == 240 and dug["net"] == 240 * 11_000 - 240 * 360 and dug["planets"] == ("gas", "storm")
    n = made["n"]
    assert made["units"] == n * 120 and made["cost"] == n * 24 * 40 * 850                     # 40 Water at 400, 40 Electrolytes at 450
    assert made["tax"] == n * 120 * 360 + n * 24 * 80 * 10                                    # out in full, in at half
    assert x[(MAIN, "factory")]["planets"] == ("barren", "temperate")
    assert lines(raw=17_400)[(COOL, "dug")]["units"] == 174                                    # a week's pull feeds fewer
    assert made["m3"] == 4 * (n * 120 * .75 + n * 24 * 80 * .19)                               # out and in, for one visit
    dear = {(r["id"], r["how"]): r for r in cmp.rows(SCH, NAMES, TIERS, VOL, PRICE, 5, 4, 24_000, pay={k: v * 2 for k, v in PRICE.items()})}
    assert dear[(COOL, "factory")]["cost"] == 2 * made["cost"] and dear[(COOL, "factory")]["value"] == made["value"]
    none = lines(price={**PRICE, ELEC: None})
    assert none[(COOL, "factory")]["net"] is None and none[(COOL, "factory")]["lacks"] == ["Electrolytes"] and none[(COOL, "dug")]["net"]


def test_your_planets_beside_the_best_their_kind_can_do():
    rows = list(lines(price={**PRICE, WATER: 900.0}).values())
    c = {"fc": {"made": {COOL: [0]}}, "raws": [{"brought": False}], "planet": "gas"}
    y = cmp.yours([c, c], sorted(rows, key=lambda r: -(r["net"] or 0)))
    assert len(y) == 1 and y[0]["n"] == 2 and y[0]["best"]["name"] == "Water" and y[0]["gain"] == 3840 * 880 - 240 * 10_640


def test_a_colony_reads_as_a_planet_template():
    """Numbered from one without the command center; what each pin makes or pulls; routes by
    way of the pins they pass."""
    pins = [{"pin_id": 90, "type_id": 1, "at": [1, 1]}, {"pin_id": 91, "type_id": 2, "product_type_id": RAW1, "heads": 8, "at": [1.123456, 2.5]},
            {"pin_id": 92, "type_id": 4, "at": [1.2, 2.6]}, {"pin_id": 93, "type_id": 5, "schematic_id": 1, "at": [1.3, 2.7]}]
    layout = {"links": [[91, 92, 0], [92, 93, 1], [90, 92, 0]], "routes": [[91, 92, RAW1, 138_336, []], [92, 93, RAW1, 3000, []], [93, 91, WATER, 20, [92]]]}
    t = json.loads(pi_fit.template(pins, layout, 5, 4_250_000.0, 13, "Gas Water", SCH, {1}))
    assert (t["CmdCtrLv"], t["Cmt"], t["Diam"], t["Pln"]) == (5, "Gas Water", 8500.0, 13)
    assert t["P"] == [{"H": 8, "La": 1.12346, "Lo": 2.5, "S": RAW1, "T": 2}, {"H": 0, "La": 1.2, "Lo": 2.6, "S": None, "T": 4}, {"H": 0, "La": 1.3, "Lo": 2.7, "S": WATER, "T": 5}]
    assert t["L"] == [{"D": 2, "Lv": 0, "S": 1}, {"D": 3, "Lv": 1, "S": 2}]
    assert t["R"] == [{"P": [1, 2], "Q": 138_336, "T": RAW1}, {"P": [2, 3], "Q": 3000, "T": RAW1}, {"P": [3, 2, 1], "Q": 20, "T": WATER}]
    layout["routes"].append([91, 93, RAW1, 1, [90]])                                          # goods passing through the command center
    assert pi_fit.template(pins, layout, 5, 4_250_000.0, 13, "x", SCH, {1}) is None


def test_what_builds_still_need_beside_hangars_and_pads(db, monkeypatch):
    from app.services import planner
    monkeypatch.setattr(planner, "started", lambda _db: [{"id": "a", "done": False}, {"id": "b", "done": False}, {"id": "c", "done": True}])
    monkeypatch.setattr(planner, "_standing", lambda _db, _b: [{"hold": {COOL: 500, 34: 9}}, {"hold": {COOL: 300, ROB: 10}}])
    monkeypatch.setattr(planner, "_hangars", lambda _db: {COOL: 100, ROB: 50})
    c = {"take": [{"id": COOL, "units": 220}], "day": {"units": {COOL: 240}}}
    a, b = cmp.build_needs(db, {COOL, ROB}, [c], NAMES)
    assert (a["name"], a["need"], a["short"], a["pad"], a["left"], a["days"]) == ("Coolant", 800, 700, 220, 480, 2.0)
    assert (b["name"], b["need"], b["short"]) == ("Robotics", 10, 0)


def test_the_compare_page_by_price_and_visit_length(client, db):
    from datetime import timedelta
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import pi
    from tests.test_blueprints_esi import ALL_SCOPES, _add_char
    from tests.test_market import MORE, PILOT
    from tests.test_planets_pi import _colony, _playable
    _playable(db)
    _add_char(db, PILOT, "Aldois", ALL_SCOPES + MORE)
    _colony(db, utcnow() - timedelta(hours=2), who=PILOT)
    for t, b in ((200, 400.0), (201, 450.0)):
        db.add(MarketPrice(type_id=t, jita_buy=b, jita_sell=b * 2, source="fuzzwork"))
    pi.forecast_all(db)
    db.commit()
    page = client.get("/industry/pi?view=compare").text
    assert "Your planets" in page and "Dug up there" in page and "Coolant" in page and "Electrolytes" in page
    assert 'price=buy&amp;days=4&amp;tier=0" aria-pressed="true"' in page
    client.get("/industry/pi?view=compare&price=sell")
    assert 'price=sell&amp;days=4&amp;tier=0" aria-pressed="true"' in client.get("/industry/pi?view=compare").text      # kept
    assert "no price" in client.get("/industry/pi?view=compare&price=home").text
    p2 = client.get("/industry/pi?view=compare&tier=2&price=buy").text
    assert "Coolant" in p2[p2.index('id="pi-compare"'):] and "Electrolytes</span>" not in p2[p2.index('id="pi-compare"'):]

from tests.test_assets import client  # noqa: F401
from tests.test_blueprints_esi import ALL_SCOPES, _add_char
import json
from datetime import timedelta
from app.db import utcnow
from app.models import PiColony, EntityName, Setting, CharacterSkill, SdeType, MapSystem
from tests.test_market import MORE, PILOT


def test_planets_show_what_each_colony_is_doing(client, db):
    now = utcnow()
    _add_char(db, PILOT, "Aldois", ALL_SCOPES + MORE)
    _add_char(db, PILOT + 1, "Nyxx Cesaille", ALL_SCOPES + MORE)
    for tid, n, vol in ((1, "Launchpad", 0), (2, "Storage Facility", 0), (3, "Command Center", 0), (4, "ECU", 0), (5, "Advanced Industry Facility", 0),
                        (100, "Base Metals", .01), (101, "Coolant", 1.5), (102, "Reactive Gas", .01)):
        db.add(SdeType(type_id=tid, name=n, group_id=1, volume=vol))
    for sid, n in ((1, "PNQY-Y"), (2, "CL-BWB")):
        db.add(MapSystem(system_id=sid, name=n, security=-.4, region_id=1, region_name="Fountain", x=0, y=0, z=0)) if False else None
    db.add(Setting(key="pi:schematics", value=json.dumps({"121": {"name": "Coolant", "cycle": 3600}, "122": {"name": "Rocket Fuel", "cycle": 3600}})))
    def pins(hrs, run=True, fill=0):
        iso = lambda d: (now + d).strftime("%Y-%m-%dT%H:%M:%SZ")
        return [{"pin_id": 1, "type_id": 3},
                {"pin_id": 2, "type_id": 4, "expiry_time": iso(timedelta(hours=hrs)), "install_time": iso(timedelta(hours=hrs - 48)), "product_type_id": 102, "qty_per_cycle": 5000, "cycle_time": 1800, "heads": 8},
                {"pin_id": 3, "type_id": 4, "expiry_time": iso(timedelta(hours=hrs + 20)), "install_time": iso(timedelta(hours=hrs - 28)), "product_type_id": 100, "qty_per_cycle": 7000, "cycle_time": 1800, "heads": 6},
                {"pin_id": 4, "type_id": 5, "schematic_id": 121, "last_cycle_start": iso(timedelta(minutes=-20 if run else -300))},
                {"pin_id": 5, "type_id": 5, "schematic_id": 122, "last_cycle_start": iso(timedelta(minutes=-20))},
                {"pin_id": 6, "type_id": 1, "contents": [{"type_id": 101, "amount": 3000}, {"type_id": 102, "amount": 90000}]},
                {"pin_id": 7, "type_id": 2, "contents": [{"type_id": 100, "amount": fill}]}]
    for i, (cid, pid, typ, hrs, run) in enumerate(((PILOT, 1, "lava", -2, True), (PILOT, 2, "gas", 4, True), (PILOT, 3, "temperate", 40, False), (PILOT, 4, "ice", 70, True),
                                                   (PILOT + 1, 5, "oceanic", 12, True), (PILOT + 1, 6, "plasma", 5, True))):
        db.add(PiColony(character_id=cid, planet_id=pid, planet_type=typ, solar_system_id=30000142, upgrade_level=5, num_pins=7, last_update=now - timedelta(hours=3), pins=json.dumps(pins(hrs, run, fill=1_200_000 if pid == 3 else 20000))))
    for i, (n, l) in enumerate((("Interplanetary Consolidation", 5), ("Command Center Upgrades", 5), ("Planetology", 5), ("Advanced Planetology", 4), ("Remote Sensing", 3))):
        db.add(EntityName(entity_id=2400 + i, name=n, category="inventory_type"))
        for c in (PILOT, PILOT + 1):
            db.add(CharacterSkill(character_id=c, skill_id=2400 + i, trained_level=l, active_level=l))
    db.commit()
    from app.services.pi import program
    html = client.get("/industry/pi?view=planets").text
    assert "STOPPED" in html and "IDLE" in html and "Rocket Fuel" in html and "100%" in html          # a stopped extractor, an idle factory, a full storage
    assert ">{:,.0f}/h<".format(sum(program(5000, 1800, 96)) / 48) in html and 'data-tags="stopped attn"' in html and 'data-tags="ok"' in html and "pl-lava" in html
    body = html[html.index('id="live"'):html.index("</main>")] if "</main>" in html else html[html.index('id="live"'):]
    assert "title=" not in body
    from app.services import pi
    assert pi.record_samples(db, now) == 6 and pi.record_samples(db, now) == 0      # once per 25 minutes
    from app.models import PiSample
    snap = json.loads(db.query(PiSample).filter_by(planet_id=3).first().data)
    assert snap["full"] and snap["storage"]["100"] == 1_200_000 and snap["extractors"][0][2] == 102
    t = pi.totals(pi.colonies(db, now))
    assert t["colonies"] == 6 and t["stopped"] == 1 and t["soon"] == 1 and t["idle"] == 1 and t["full"] == 1
    for name, url in (("planets", "/industry/pi"), ("jobs", "/industry/jobs"), ("slots", "/industry/slots"), ("market", "/industry/market"), ("wallet", "/wallet")):
        r = client.get(url)
        assert r.status_code == 200, (name, r.status_code)


def test_factories_are_grouped_by_schematic_and_names_are_fetched(db, monkeypatch):
    import asyncio
    from app.services import pi
    db.add(PiColony(character_id=1, planet_id=9, planet_type="gas", solar_system_id=1, upgrade_level=5, num_pins=3,
                    pins=json.dumps([{"pin_id": i, "type_id": 5, "schematic_id": 124} for i in range(3)] +
                                    [{"pin_id": 9, "type_id": 5, "schematic_id": 66}])))
    db.commit()
    assert pi.missing_schematics(db) == {66, 124}
    got = []

    async def fake_get(path, **_kw):
        got.append(path)
        return {"schematic_name": {"/universe/schematics/124": "Oxygen", "/universe/schematics/66": "Coolant"}[path], "cycle_time": 3600}
    monkeypatch.setattr(pi.esi, "get", fake_get)
    asyncio.run(pi.resolve_schematics(db, pi.missing_schematics(db)))
    assert not pi.missing_schematics(db) and len(got) == 2
    col = pi.colonies(db, utcnow())[1][0]
    assert [(g["name"], g["n"]) for g in col["fac_groups"]] == [("Coolant", 1), ("Oxygen", 3)]


def test_real_output_comes_from_storage_changes_between_snapshots(db):
    from app.models import PiSample
    from app.services import pi
    t0 = utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=2)
    iso = lambda d: (t0 + d).strftime("%Y-%m-%dT%H:%M:%SZ")
    ext = [[iso(timedelta(0)), iso(timedelta(hours=10)), 2268, 5000, 1800]]
    facs = {"3683": [4, 4, 2, 3600]}                         # four P2 factories (Oxygen), all running
    price = {"3683": 500.0}
    snaps = [  # hour, Oxygen in storage, full
        (0, 1000, False), (5, 1800, False), (10, 2600, True),   # +800, +800 made; full from hour 10
        (15, 400, False),                                        # -2200: hauled to the skyhook
        (20, 900, False)]                                        # +500; extractor expired at 10 → stopped
    for h, amt, full in snaps:
        db.add(PiSample(character_id=1, planet_id=9, taken_at=t0 + timedelta(hours=h),
                        data=json.dumps({"storage": {"3683": amt}, "full": full, "factories": facs,
                                         "extractors": ext, "price": price})))
    db.commit()
    led = pi.ledger(db, now=t0 + timedelta(hours=20))
    p = led["planets"][(1, 9)]
    assert p["made"] == (800 + 800 + 500) * 500 and p["hauled"] == 2200 * 500
    assert p["full_h"] == 5 and p["down_h"] == 10                 # full 10→15; stopped from 10 on
    assert p["isk_h"] == 4 * 5 * 500                              # four running P2 factories now
    m = led["months"][t0.strftime("%Y-%m")]
    assert m["made"] == p["made"] and led["this_month"] == p["made"]


ISO = "%Y-%m-%dT%H:%M:%SZ"
SCH = {"1": {"name": "Water", "cycle": 1800}, "2": {"name": "Electrolytes", "cycle": 1800}, "3": {"name": "Coolant", "cycle": 3600}}


def _types(db):
    for tid, n, vol in ((1, "Launchpad", 0), (2, "Storage Facility", 0), (4, "ECU", 0), (5, "Factory", 0), (100, "Aqueous Liquids", .005),
                        (101, "Ionic Solutions", .005), (200, "Water", .19), (201, "Electrolytes", .19), (300, "Coolant", .75)):
        db.add(SdeType(type_id=tid, name=n, group_id=1, volume=vol))
    db.add(Setting(key="pi:schematics", value=json.dumps(SCH)))


def _ecu(now, pin, raw, start_h, end_h, base=7000, cycle=3600):
    return {"pin_id": pin, "type_id": 4, "product_type_id": raw, "qty_per_cycle": base, "cycle_time": cycle, "heads": 8,
            "install_time": (now + timedelta(hours=start_h)).strftime(ISO), "expiry_time": (now + timedelta(hours=end_h)).strftime(ISO)}


def _factories(now, counts):
    return [{"pin_id": 50 + 10 * s + i, "type_id": 5, "schematic_id": s, "last_cycle_start": (now - timedelta(minutes=5)).strftime(ISO)}
            for s, n in counts.items() for i in range(n)]


def test_extraction_follows_ccps_falling_yield():
    """Base 6,965 on a one-day program of quarter-hour cycles (CCP's worked example) gives about
    21,400 an hour, not base times four; the same deposit over a week gives far less an hour."""
    from app.services import pi
    day, week = pi.program(6965, 900, 96), pi.program(6965, 7200, 84)
    assert 21_000 < sum(day) / 24 < 21_800 and 8_400 < sum(week) / 168 < 8_900
    three = pi.program(7000, 3600, 72)
    assert sum(three) == 980_258 and three[0] > 3 * three[-1]


def test_each_raw_says_what_it_pulls_what_is_needed_and_how_long_it_lasts(db):
    """Two raws, two P1 factories each (12,000 an hour each). One is pulled a little faster than
    it is used; the other's program was left off on purpose and lives from its stock."""
    from app.services import pi
    now = utcnow()
    _types(db)
    db.add(PiColony(character_id=1, planet_id=9, planet_type="gas", solar_system_id=1, upgrade_level=5, num_pins=9, last_update=now,
                    pins=json.dumps([_ecu(now, 1, 100, 0, 70), _ecu(now, 2, 101, -80, -10),
                                     {"pin_id": 3, "type_id": 2, "contents": [{"type_id": 101, "amount": 600_000}]},
                                     *_factories(now, {1: 2, 2: 2, 3: 2})])))
    db.commit()
    c = pi.colonies(db, now)[1][0]
    raw = {r["name"]: r for r in c["raws"]}
    aq, ion = raw["Aqueous Liquids"], raw["Ionic Solutions"]
    assert aq["uses"] == ion["uses"] == 12_000 and 110 < aq["pct"] < 120 and aq["lasts"] > 70
    assert ion["pull"] == 0 and abs(ion["lasts"] - 50) <= 3                       # 600,000 at 12,000 an hour
    assert [e["state"] for e in c["extractors"]] == ["ok", "off"]
    assert c["state"] == "ok" and not c["attention"]
    # two days on, with nobody having opened it: the stock is counted down, not frozen
    later = {r["name"]: r for r in pi.colonies(db, now + timedelta(hours=40))[1][0]["raws"]}
    assert abs(later["Ionic Solutions"]["stock"] - 120_000) < 13_000 and later["Ionic Solutions"]["lasts"] <= 12


def test_a_planet_that_only_makes_goods_you_bring_is_no_problem(db):
    from app.services import pi
    now = utcnow()
    _types(db)
    db.add(PiColony(character_id=1, planet_id=9, planet_type="barren", solar_system_id=1, upgrade_level=5, num_pins=9, last_update=now,
                    pins=json.dumps(_factories(now, {3: 6}))))
    db.commit()
    c = pi.colonies(db, now)[1][0]
    assert c["state"] == "stock" and not c["attention"] and c["idle"] == 0


def test_a_stopped_planet_never_keeps_a_later_one_quiet(db):
    """One planet has been stopped for days. Another of the same pilot reaches the four-hour
    window: that is a new message. One left off on purpose is not counted, now or later."""
    from sqlalchemy import select
    from app.models.core import Notification
    from app.services import alerts
    now = utcnow()
    _add_char(db, PILOT, "Aldois", ALL_SCOPES + MORE)

    def colony(pid, end_h, seen_h):
        db.add(PiColony(character_id=PILOT, planet_id=pid, planet_type="gas", solar_system_id=1, upgrade_level=5, num_pins=1,
                        last_update=now + timedelta(hours=seen_h), pins=json.dumps([_ecu(now, 1, 100, end_h - 70, end_h)])))
    colony(1, -50, -100)                                    # ran out behind your back
    colony(2, -90, -80)                                     # had ended when you last opened it
    colony(3, 30, -40)
    db.commit()

    def messages():
        alerts.queue_alerts(db)
        db.commit()
        return [n.title for n in db.scalars(select(Notification).where(Notification.kind == "pi_extractor").order_by(Notification.id))]
    assert messages() == ["🪐 Aldois: 1 planet stopped"]
    assert len(messages()) == 1                              # nothing new
    db.get(PiColony, (PILOT, 3)).pins = json.dumps([_ecu(now, 1, 100, -67, 3)])
    db.commit()
    assert messages()[1:] == ["🪐 Aldois: 2 planets ending within 4h (1 already stopped)"]
    assert len(messages()) == 2


def test_snapshots_are_added_up_once_and_the_old_ones_go(db):
    """The day lines and the snapshots not added up yet give the same figures before and after
    the roll-up; running it twice changes nothing; snapshots older than two weeks are dropped,
    but never a planet's newest."""
    from app.models import PiDay, PiSample
    from app.services import pi
    now = utcnow().replace(hour=12, minute=0, second=0, microsecond=0)
    t0 = now - timedelta(days=30)
    ext = [[t0.strftime(ISO), (t0 + timedelta(days=60)).strftime(ISO), 100, 7000, 3600]]
    for d in range(31):
        db.add(PiSample(character_id=1, planet_id=9, taken_at=t0 + timedelta(days=d), data=json.dumps(
            {"storage": {"300": 100 * d if d < 20 else 100 * (d - 20)}, "full": False, "factories": {"300": [2, 2, 2, 3600]},
             "extractors": ext, "price": {"300": 1000.0}, "basis": "buy"})))
    db.add(PiSample(character_id=2, planet_id=8, taken_at=t0, data=json.dumps({"storage": {}, "factories": {}, "extractors": []})))
    db.commit()

    def figures():
        led = pi.ledger(db, now)
        return {k: (round(p["made"]), round(p["hauled"]), round(p["down_h"])) for k, p in led["planets"].items()}, \
            {m: round(v["made"]) for m, v in led["months"].items()}
    before = figures()
    assert before[0][(1, 9)] == (29 * 100 * 1000, 1900 * 1000, 0)
    pi.roll_up(db, now)
    db.commit()
    assert figures() == before and db.query(PiDay).count() == 32
    pi.roll_up(db, now)
    db.commit()
    assert figures() == before
    left = db.query(PiSample).all()
    assert min(pi._aware(s.taken_at) for s in left if s.planet_id == 9) >= now - timedelta(days=14)
    assert [s.planet_id for s in left].count(8) == 1


def test_isk_an_hour_is_never_more_than_the_raw_allows(db):
    """Ten Water factories on one tired extractor: the page used to claim all ten."""
    from app.services import pi
    now = utcnow()
    raw = [{"name": "Aqueous Liquids", "pull": 20_000, "uses": 60_000, "stock": 0, "lasts": 1}]
    assert round(pi._supply(raw, 1, 1)) == 133
    snap = {"factories": {"200": [10, 10, 1, 1800]}, "price": {"200": 100.0}, "supply": pi._supply(raw, 1, 1)}
    assert round(pi._rate(snap, now)) == 13_333


# ------------------------------------------------------------------ played forward

PI_SDE = {"schematics": {"1": {"name": "Water", "cycle": 1800, "out": 200, "qty": 20, "in": {"100": 3000}},
                         "2": {"name": "Electrolytes", "cycle": 1800, "out": 201, "qty": 20, "in": {"101": 3000}},
                         "3": {"name": "Coolant", "cycle": 3600, "out": 300, "qty": 5, "in": {"200": 40, "201": 40}}},
          "pins": {"1": ["launchpad", 10000], "2": ["storage", 12000]}}
SYSTEM = 30_009_001


def _playable(db, jbv=11_000.0):
    from app.models import MarketPrice, SdeGroup, SdePlanet
    _types(db)
    db.add(Setting(key="pi:sde", value=json.dumps(PI_SDE)))
    for g, n in ((90, "Basic Commodities - Tier 1"), (91, "Refined Commodities - Tier 2")):
        db.add(SdeGroup(group_id=g, name=n, category_id=43))
    db.flush()
    for t, g in ((200, 90), (201, 90), (300, 91)):
        db.get(SdeType, t).group_id = g
    db.add(MarketPrice(type_id=300, jita_buy=jbv, jita_sell=jbv * 1.1, source="fuzzwork"))
    db.add(SdePlanet(planet_id=9, number=4, radius=5e6))
    db.add(MapSystem(system_id=SYSTEM, name="QZ-09", security=-.4, region_id=1, constellation_id=1, region_name="Somewhere", x=0, y=0, z=0))
    db.commit()


def _stock_planet(raw=600_000, coolant=0):
    """Two raws in store, two factories on each, two Coolant factories, nothing extracted."""
    pins = [{"pin_id": 3, "type_id": 2, "contents": [{"type_id": 100, "amount": raw}, {"type_id": 101, "amount": raw}]},
            {"pin_id": 4, "type_id": 1, "contents": [{"type_id": 300, "amount": coolant}]}]
    routes, pid = [], 50
    for s, takes, gives, to in ((1, (100,), 200, 3), (2, (101,), 201, 3), (3, (200, 201), 300, 4)):
        for _ in range(2):
            pins.append({"pin_id": pid, "type_id": 5, "schematic_id": s})
            routes += [[3, pid, t, 1] for t in takes] + [[pid, to, gives, 1]]
            pid += 1
    return pins, routes


def _colony(db, now, raw=600_000, coolant=0, planet=9, who=1):
    pins, routes = _stock_planet(raw, coolant)
    db.add(PiColony(character_id=who, planet_id=planet, planet_type="gas", solar_system_id=SYSTEM, upgrade_level=5, num_pins=len(pins),
                    last_update=now, pins=json.dumps(pins), layout=json.dumps({"routes": routes, "links": []})))
    db.commit()


def test_a_colony_is_played_once_and_the_page_only_looks_up_the_hour(client, db):
    """600,000 of each raw feed two Coolant factories for about fifty hours. A day later the page
    says so without anyone opening the planet, in ISK a day after tax; two days on it has stopped."""
    from app.services import pi
    now = utcnow().replace(microsecond=0)
    _playable(db)
    _add_char(db, PILOT, "Aldois", ALL_SCOPES + MORE)
    _colony(db, now - timedelta(hours=24), who=PILOT)
    assert pi.forecast_all(db) == 1 and pi.forecast_all(db) == 0            # once, until it is read again
    db.commit()
    c = pi.colonies(db, now)[PILOT][0]
    assert c["system"] == "QZ-09 IV" and c["ahead"] and 24 <= c["runs"] <= 28 and c["state"] in ("ok", "stock")
    assert 230 <= c["day"]["units"][300] <= 240 and c["tax_from"] == "assumed"
    n = c["day"]["units"][300]
    assert c["day"]["net"] == n * 11_000 - n * 360 and not c["day"]["missing"]             # 5% of 7,200 is 360 a unit
    later = pi.colonies(db, now + timedelta(hours=30))[PILOT][0]
    assert later["state"] == "stopped" and later["attention"] and later["runs"] == 0
    page = client.get("/industry/pi?view=planets").text
    assert "ISK / day, after tax" in page and "QZ-09 IV" in page and "Forecast unchecked" in page
    # your own rate for the system goes before the wallet's; an empty field takes it back
    from tests.test_manufacturing import _csrf
    token = _csrf(client)
    client.post("/industry/pi/tax", data={"csrf": token, f"tax_{SYSTEM}": "12.5"})
    db.expire_all()
    assert (pi.colonies(db, now)[PILOT][0]["tax"], pi.colonies(db, now)[PILOT][0]["tax_from"]) == (12.5, "set")
    client.post("/industry/pi/tax", data={"csrf": token, f"tax_{SYSTEM}": ""})
    db.expire_all()
    assert pi.colonies(db, now)[PILOT][0]["tax_from"] == "assumed"


def test_a_visit_is_checked_against_what_the_customs_tax_says_was_taken_off(db):
    """Forty hours after a visit with 100 Coolant on the pad: the goods are flown off and 40 are
    left. The tax paid at 5% gives the units to the last one, and the rate itself is learned."""
    from app.models import PiVisit, WalletJournal
    from app.services import pi
    now = utcnow().replace(microsecond=0)
    _playable(db)
    before, seen = now - timedelta(hours=49), now - timedelta(hours=9)
    _colony(db, before, coolant=100)
    pi.forecast_all(db)
    was = db.get(PiColony, (1, 9))
    said = pi.forecast(was)["made"][300][40]
    pi.note_visit(db, was, _stock_planet(100_000, 40)[0], seen)
    off = 100 + said - 5 - 40                                                # five fewer than forecast
    db.add(WalletJournal(id=1, owner_type="character", owner_id=1, date=seen - timedelta(minutes=3), ref_type="planetary_export_tax",
                         amount=-360.0 * off, context_id=9, context_id_type="planet_id"))
    db.commit()
    assert pi.close_visits(db, now) == 1
    v = db.query(PiVisit).one()
    assert (v.made, v.rate, v.closed) == (said - 5, 5.0, True)
    assert pi.tax_rate(pi._json_setting(db, pi.TAX_KEY), 9, SYSTEM) == (5.0, "wallet")
    a = pi.accuracy(db)
    assert a["visits"] == 1 and 97 <= a["pct"] <= 99 and a["off"] <= 3 and not a["checked"]


def test_a_visit_without_a_tax_line_is_never_a_made_up_figure(db):
    from app.models import PiVisit
    from app.services import pi
    now = utcnow().replace(microsecond=0)
    _playable(db)
    _colony(db, now - timedelta(hours=49), coolant=300)
    pi.forecast_all(db)
    was = db.get(PiColony, (1, 9))
    pi.note_visit(db, was, _stock_planet(100_000, 0)[0], now - timedelta(hours=9))
    assert pi.close_visits(db, now - timedelta(hours=8)) == 0                # the wallet may still be behind
    assert pi.close_visits(db, now) == 1 and db.query(PiVisit).one().made is None and pi.accuracy(db)["visits"] == 0


def test_the_tax_rate_is_the_one_that_gives_whole_units():
    from app.services import pi
    # P2 comes in fives: 1,080 ISK is five at 3%, never three at 5%; 360 is five at 1%, never one
    assert pi._export_rate([1080.0 * 983], 7200, 3000, None, 5) == 3.0
    assert pi._export_rate([360.0 * 1057], 7200, 5000, None, 5) == 1.0
    assert pi._export_rate([1800.0 * 200], 7200, 1000, None, 5) == 5.0
    assert pi._export_rate([12.0 * 20 * 1244], 400, 25_000, None, 20) == 3.0                   # and P1 in twenties
    assert pi._export_rate([1080.0 * 400], 7200, 2000, 3.0, 5) == 3.0
    assert pi._export_rate([216.0 * 1003], 7200, 1000, None, 5) == 3.0                         # a load split by hand
    assert pi._export_rate([1234.567], 7200, 10, None, 5) is None


def test_a_planets_tax_is_learned_from_what_was_paid_there_before(db):
    """Two planets in one system at 3% and 1%, each paid at four times: both are found before
    any new visit, and a planet without payments goes by your other planets."""
    from app.models import WalletJournal
    from app.services import pi
    now = utcnow().replace(microsecond=0)
    _playable(db)
    for p in (9, 10, 11):
        _colony(db, now - timedelta(hours=5), planet=p)
    pi.forecast_all(db)
    assert pi.tax_rate({}, 9, SYSTEM) == (5.0, "assumed")
    for i, (p, isk) in enumerate([(9, 1080 * k) for k in (983, 269, 385, 412, 183)] + [(10, 360 * k) for k in (1057, 736, 911, 640)] + [(11, 1080 * 7)]):
        db.add(WalletJournal(id=i + 1, owner_type="character", owner_id=1, date=now - timedelta(days=3 * i + 1), ref_type="planetary_export_tax",
                             amount=-float(isk), context_id=p, context_id_type="planet_id"))
    db.commit()
    assert pi.learn_rates(db, now) == 2
    tax = pi._json_setting(db, pi.TAX_KEY)
    assert pi.tax_rate(tax, 9, SYSTEM) == (3.0, "wallet") and pi.tax_rate(tax, 10, SYSTEM) == (1.0, "wallet")
    assert pi.tax_rate(tax, 11, SYSTEM)[1] == "assumed" and pi.learn_rates(db, now) == 0


def test_only_the_planets_opened_in_game_are_read_again(db, monkeypatch):
    import asyncio
    from app.esi import client as esi, resolver
    from app.models import EsiToken, SyncState
    from app.services import market, pi, prices
    _add_char(db, 11, "Planeteer", "esi-planets.manage_planets.v1")
    db.commit()
    stamp = {1: "2026-12-01T00:00:00Z", 2: "2026-12-01T00:00:00Z"}
    read = []

    async def token(_db, _cid):
        return "tok"

    async def listing(db, key, path, **_k):
        state = db.get(SyncState, key) or SyncState(key=key)
        db.add(state)
        state.etag, state.expires_at = "E", utcnow() + timedelta(minutes=10)
        return esi.EsiResult(data=[{"planet_id": i, "solar_system_id": SYSTEM, "planet_type": "gas", "last_update": at, "num_pins": 1,
                                    "upgrade_level": 5} for i, at in stamp.items()], not_modified=False, expires_at=state.expires_at)

    async def get(path, **_k):
        read.append(int(path.rsplit("/", 1)[1]))
        return {"pins": [{"pin_id": 7, "type_id": 1, "latitude": 1.23456, "longitude": 2.0}],
                "routes": [{"source_pin_id": 7, "destination_pin_id": 8, "content_type_id": 300, "quantity": 5, "route_id": 1}],
                "links": [{"source_pin_id": 7, "destination_pin_id": 8, "link_level": 2}]}

    async def nothing(*_a, **_k):
        return None
    monkeypatch.setattr(market, "_tokens_with", lambda db, scope: [db.get(EsiToken, 11)])
    for mod, name, fn in ((esi, "access_token", token), (esi, "get_cached_paged", listing), (esi, "get", get),
                          (pi, "resolve_schematics", nothing), (prices, "ensure", nothing), (resolver, "resolve_names", nothing)):
        monkeypatch.setattr(mod, name, fn)
    asyncio.run(market.sync_planets())
    assert sorted(read) == [1, 2]
    db.expire_all()
    c = db.get(PiColony, (11, 1))
    assert json.loads(c.layout) == {"routes": [[7, 8, 300, 5, []]], "links": [[7, 8, 2]]} and json.loads(c.pins)[0]["at"] == [1.23456, 2.0]
    read.clear()
    stamp[2] = "2026-12-02T00:00:00Z"
    asyncio.run(market.sync_planets())
    assert read == [2]
    stamp.pop(1)                                                             # a colony given up goes
    asyncio.run(market.sync_planets())
    db.expire_all()
    assert [x.planet_id for x in db.query(PiColony).all()] == [2]


def test_planet_recipes_and_sizes_come_from_ccps_data(db, monkeypatch):
    import asyncio
    import io
    import zipfile
    from app.models import SdePlanet
    from app.services import pi, sde
    from tests.test_manufacturing import _fake_http, _sde_zip
    data = io.BytesIO(_sde_zip())
    with zipfile.ZipFile(data) as z:
        files = {n: z.read(n).decode() for n in z.namelist()}

    def line(r):
        return "\n" + json.dumps(r)
    files["sde/groups.jsonl"] += line({"_key": 1030, "name": {"en": "Spaceports"}, "categoryID": 41})
    files["sde/types.jsonl"] += line({"_key": 2544, "name": {"en": "Gas Launchpad"}, "groupID": 1030, "capacity": 10000.0, "volume": 0, "published": True})
    files["sde/planetSchematics.jsonl"] = json.dumps({"_key": 66, "cycleTime": 3600, "name": {"en": "Coolant"}, "pins": [2480], "types": [
        {"_key": 9832, "isInput": False, "quantity": 5}, {"_key": 2390, "isInput": True, "quantity": 40}, {"_key": 3645, "isInput": True, "quantity": 40}]})
    files["sde/mapPlanets.jsonl"] = json.dumps({"_key": 40_000_001, "celestialIndex": 7, "radius": 5_060_000.0, "solarSystemID": 1, "typeID": 13})
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for n, t in files.items():
            z.writestr(n, t)
    _fake_http(monkeypatch, out.getvalue())
    got = asyncio.run(sde.import_sde(force=True))
    assert "error" not in got, got
    db.expire_all()
    assert pi.recipes(db) == {66: {"name": "Coolant", "cycle": 3600, "out": 9832, "qty": 5, "in": {2390: 40, 3645: 40}}}
    assert pi._json_setting(db, sde.PI_KEY)["pins"]["2544"] == ["launchpad", 10000.0]
    p = db.get(SdePlanet, 40_000_001)
    assert (p.number, p.radius) == (7, 5_060_000.0) and pi.roman(7) == "VII"


# ------------------------------------------------------------------ the views

def test_the_views_show_the_days_ahead_what_to_do_and_the_history(client, db):
    from app.services import pi
    now = utcnow().replace(microsecond=0)
    _playable(db)
    for i, n in enumerate(("Aldois", "Nyxx")):
        _add_char(db, PILOT + i, n, ALL_SCOPES + MORE)
    _colony(db, now - timedelta(hours=46), coolant=100, who=PILOT)            # stops within hours
    _colony(db, now, raw=1_000_000, planet=10, who=PILOT + 1)                 # three and a half days of raw
    pi.forecast_all(db)
    pi.record_samples(db, now)
    db.commit()
    today = client.get("/industry/pi").text
    assert "Next four days" in today and "Needs you" in today and today.count('class="pt-bar"') == 2
    todo = today[today.index('id="pi-todo"'):today.index("Ready to haul")]
    assert "QZ-09 IV" in todo and "Restart Aqueous Liquids + Ionic Solutions" in todo and "Nyxx" not in todo      # the other one can wait
    assert "sg-x" in today and "sg-s" in today
    history = client.get("/industry/pi?view=history").text
    assert "Made per day" in history and history.count("<i style=\"height:") == 30 and "Customs tax" in history
    for group in ("pilot", "system", "product"):
        assert "QZ-09" in client.get(f"/industry/pi?view=planets&group={group}").text
    assert "Pilot skills" not in today and client.get("/industry/pi?view=nonsense").status_code == 200
    win = client.get(f"/industry/pi/planet/{PILOT}/9/window").text
    assert "Water" in win and "Coolant" in win and "Reset for 4 days" in win and "Export tax 5%" in win
    assert client.get(f"/industry/pi/planet/{PILOT}/999/window").status_code == 404


def test_the_aim_for_a_raw_uses_up_the_stock_and_no_more(db):
    """12,000 an hour are used. With nothing in store and four days to go the aim is just that;
    two days in store halve it; four days or more in store: leave it off."""
    from app.services import pi, pi_page
    now = utcnow()
    _playable(db)

    def raw(stock):
        c = {"pins": [_ecu(now, 1, 100, 0, 70)], "names": {100: "Aqueous Liquids"},
             "raws": [{"name": "Aqueous Liquids", "uses": 12_000, "stock": stock, "pull": 0, "lasts": None, "brought": False}]}
        return pi_page.advice(c, 4)[0]
    assert (raw(0)["do"], raw(0)["aim"], raw(0)["fit"]) == ("Restart", 12_000, "ok")           # base 7,000 over four days: 11,870
    assert raw(576_000)["aim"] == 6_000 and raw(576_000)["fit"] == "over"
    assert raw(1_152_000)["do"] == "Leave off"
    week = pi_page.advice({"pins": [_ecu(now, 1, 100, 0, 70)], "names": {100: "Aqueous Liquids"},
                           "raws": [{"name": "Aqueous Liquids", "uses": 12_000, "stock": 0}]}, 7)[0]
    assert week["fit"] == "under" and 8_400 < week["gives"] < 8_900
    assert [pi_page.cycle_for(h) for h in (24, 48, 70, 96, 168, 336)] == [900, 1800, 3600, 3600, 7200, 14_400]
    assert pi.program(7000, 3600, 96)


def test_a_reset_run_is_one_list_a_pilot_with_their_own_deluge(client, db, monkeypatch):
    """Each pilot flies their own planets' goods home. What a committed build still needs goes
    to the stockpile, the rest is for sale, and a click changes either for good."""
    from app.services import pi, planner
    from tests.test_manufacturing import _csrf
    now = utcnow().replace(microsecond=0)
    _playable(db)
    for i, n in enumerate(("Aldois", "Nyxx")):
        _add_char(db, PILOT + i, n, ALL_SCOPES + MORE)
    for i, n in enumerate(("Upwell Hauler", "Transport Ships", "Spaceship Command", "Industry")):
        db.add(EntityName(entity_id=2500 + i, name=n, category="inventory_type"))
        db.add(CharacterSkill(character_id=PILOT, skill_id=2500 + i, trained_level=5, active_level=5))
    _colony(db, now - timedelta(minutes=5), coolant=1000, who=PILOT)
    _colony(db, now - timedelta(minutes=5), coolant=400, planet=10, who=PILOT + 1)
    pi.forecast_all(db)
    db.commit()
    page = client.get("/industry/pi?view=run").text
    first, second = page.split('class="ore-panel pi-char pt-run"')[1:]
    assert "Coolant\t1000" in first and "45,000" in first
    assert "Coolant\t400" in second and "no Deluge" in second
    assert "For sale" in first and "Copy stockpile" not in page and "Leave off" not in first
    monkeypatch.setattr(planner, "reserved", lambda _db, *_a, **_k: {300: 50})
    assert "Copy stockpile" in client.get("/industry/pi?view=run").text
    client.post("/industry/pi/dest", data={"csrf": _csrf(client), "type_id": "300", "to": "sell"})
    assert "Copy stockpile" not in client.get("/industry/pi?view=run").text
    # the visit length you picked is kept
    client.get("/industry/pi?view=run&days=3")
    assert 'days=3" aria-pressed="true"' in client.get("/industry/pi?view=run").text

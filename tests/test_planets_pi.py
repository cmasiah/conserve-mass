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
        db.add(PiColony(character_id=cid, planet_id=pid, planet_type=typ, solar_system_id=30000142, upgrade_level=5, num_pins=7, last_update=now, pins=json.dumps(pins(hrs, run, fill=1_200_000 if pid == 3 else 20000))))
    for i, (n, l) in enumerate((("Interplanetary Consolidation", 5), ("Command Center Upgrades", 5), ("Planetology", 5), ("Advanced Planetology", 4), ("Remote Sensing", 3))):
        db.add(EntityName(entity_id=2400 + i, name=n, category="inventory_type"))
        for c in (PILOT, PILOT + 1):
            db.add(CharacterSkill(character_id=c, skill_id=2400 + i, trained_level=l, active_level=l))
    db.commit()
    html = client.get("/industry/pi").text
    assert "STOPPED" in html and "IDLE" in html and "Rocket Fuel" in html and "100%" in html          # a stopped extractor, an idle factory, a full storage
    assert "8× 10,000/h" in html and 'data-tags="stopped attn"' in html and 'data-tags="ok"' in html and "pl-lava" in html
    body = html[html.index('id="live"'):html.index("</main>")] if "</main>" in html else html[html.index('id="live"'):]
    assert "title=" not in body
    from app.services import pi
    assert pi.record_samples(db, now) == 6 and pi.record_samples(db, now) == 0      # once per 25 minutes
    from app.models import PiSample
    snap = json.loads(db.query(PiSample).filter_by(planet_id=3).first().data)
    assert snap["full"] and snap["storage"]["100"] == 1_200_000 and snap["extractors"][0][2] == 102
    t = pi.totals(pi.colonies(db, now))
    assert t["colonies"] == 6 and t["stopped"] == 1 and t["soon"] == 2 and t["idle"] == 1 and t["full"] == 1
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

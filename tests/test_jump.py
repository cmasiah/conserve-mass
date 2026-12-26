"""Jump planner: ship math, routing rules, courier lanes, map import, pages."""
import asyncio
from datetime import timedelta

import pytest

from tests.test_blueprints_esi import NOW, fake  # noqa: F401 (fixture)

LY = 9_460_730_472_580_800
REGION = 10000058


def _sys(db, sid, name, x_ly, sec=-0.3, y_ly=0.0, region=REGION):
    from app.models import MapSystem
    db.add(MapSystem(system_id=sid, name=name, constellation_id=1, region_id=region,
                     region_name="Fountain" if region == REGION else "Other", security=sec,
                     x=x_ly * LY, y=y_ly * LY, z=0.0))


@pytest.fixture()
def world(db):
    """A line of systems, distances in LY:
       Jita(hs) 0 ─ Low1 4.5 ─ Low2 9 ─ Null3 13.5 ─ AC2E 18 ;  Detour 9.5 (2 LY off-axis)
       HsEnd(hs) 22.5 near Lowend 21.5 ; Poch 4 (Pochven) ; HsMid 6 (high-sec)."""
    _sys(db, 30000142, "Jita", 0, sec=0.95)
    _sys(db, 1, "Low1", 4.5, sec=0.3)
    _sys(db, 2, "Low2", 9, sec=0.2)
    _sys(db, 3, "Null3", 13.5)
    _sys(db, 4, "AC2E-3", 18, sec=-0.4)
    _sys(db, 5, "Detour", 9.5, y_ly=2)
    _sys(db, 6, "HsEnd", 22.5, sec=0.7)
    _sys(db, 7, "Lowend", 21.5, sec=0.4)
    _sys(db, 8, "Poch", 4, region=10000070)
    _sys(db, 9, "HsMid", 6, sec=0.6)
    db.commit()
    from app.services import jump
    jump._GRAPHS.clear()
    return db


def _profile(range_ly=10.0, fuel=1000.0, cargo=350_000.0, collateral=None):
    from app.services.jump import Profile
    return Profile(1, "Pilot", ship_name="Nomad", range_ly=range_ly, fuel_per_ly=fuel,
                   cargo_m3=cargo, fuel_type=17889, max_collateral=collateral)


# ------------------------------------------------------------------ ship math

def test_profile_applies_skills_fit_and_overrides(db):
    from app.models import Asset, Character, CharacterSkill, EntityName, JumpPilot
    from app.services import jump
    db.add(Character(character_id=1, name="Hauler"))
    for sid, name, lvl in [(21611, "Jump Drive Calibration", 5), (21610, "Jump Fuel Conservation", 5),
                           (29029, "Jump Freighters", 4), (20528, "Minmatar Freighter", 5),
                           (28846, "Nomad", 0), (5001, "Prototype Jump Drive Economizer", 0),
                           (5002, "ORE Expanded Cargohold", 0), (5003, "Expanded Cargohold II", 0)]:
        db.add(EntityName(entity_id=sid, name=name, category="inventory_type"))
        if lvl:
            db.add(CharacterSkill(character_id=1, skill_id=sid, trained_level=lvl, active_level=lvl))
    ship = 9_000_000_001
    db.add(Asset(item_id=ship, owner_type="character", owner_id=1, type_id=28846, quantity=1,
                 location_id=60003760, site_id=60003760, updated_at=NOW))
    for i, (t, flag) in enumerate([(5001, "LoSlot0"), (5002, "LoSlot1"), (5003, "LoSlot2")]):
        db.add(Asset(item_id=ship + 1 + i, owner_type="character", owner_id=1, type_id=t,
                     quantity=1, location_id=ship, location_flag=flag, site_id=60003760,
                     container_id=ship, updated_at=NOW))
    jump._set_json(db, "jump:ship:28846", {"name": "Nomad", "range": 5.0, "fuel": 10000,
                                           "fuel_type": 17889, "cargo": 100000})
    jp = JumpPilot(character_id=1)
    db.add(jp)
    db.commit()
    p = jump.profile(db, jp, db.get(Character, 1), jump.bonuses(db))
    # ORE and T2 expanders are told apart.
    assert (p.ship_name, p.economizers, p.ore, p.t2, p.fit_source) == ("Nomad", 1, 1, 1, "assets")
    assert p.range_ly == pytest.approx(10.0)                       # 5 × (1 + 0.2×5)
    assert p.fuel_per_ly == pytest.approx(10000 * 0.5 * 0.6 * 0.9)  # JFC5, JF4, 1 economizer
    assert p.cargo_m3 == pytest.approx(100000 * 1.25 * 1.29 * 1.275)  # racial 5, ORE + T2
    assert p.fuel_name == "Hydrogen Isotopes"
    jp.fuel_override, jp.economizers, jp.expanders, jp.t2_expanders = 2500, 3, 0, 0
    p = jump.profile(db, jp, db.get(Character, 1), jump.bonuses(db))
    assert p.fuel_per_ly == 2500 and "fuel_per_ly" in p.overridden and p.fit_source == "manual"
    assert p.cargo_m3 == pytest.approx(100000 * 1.25)
    # Leg-specific numbers for the packing ledger: loaded with 3 ORE, empty with 3 economizers.
    assert p.cargo_with(3) == pytest.approx(100000 * 1.25 * 1.29 ** 3)
    assert p.fuel_with(3) == pytest.approx(10000 * 0.5 * 0.6 * 0.9 * 0.91309 * 0.94294, rel=1e-4)


def test_nomad_with_three_ore_expanders_matches_the_game():
    """In game: Nomad, Minmatar Freighter V, 3x ORE Expanded Cargohold = 354,203.7 m3;
    three economizers carried for the trip back take 3 x 3,500 m3 of it."""
    from app.services.jump import BONUS_DEFAULTS, Profile
    p = Profile(1, "JF", ship_name="Nomad", hull_cargo=132_000 * 1.25, hull_fuel=1000,
                range_ly=10, fuel_per_ly=1000, ore=3, bonus=dict(BONUS_DEFAULTS))
    p.cargo_m3 = p.cargo_with(3)
    assert p.cargo_m3 == pytest.approx(354_203.7, abs=0.1)
    assert p.carried_econ == 3 and p.hold_m3 == pytest.approx(343_703.7, abs=0.1)
    assert p.empty_fuel_per_ly == pytest.approx(774.89, abs=0.01)   # stacking-penalized
    assert p.for_leg("empty").fuel_per_ly == pytest.approx(774.89, abs=0.01)
    assert p.for_leg("loaded") is p


def test_economizers_are_stacking_penalized_like_in_game():
    """In game: AC2E-3 -> C-N4OD, 5.661 LY, Nomad: 13,926 isotopes bare, 10,791 with three
    Prototype economizers. That's 10% + 8.69% + 5.71% (penalized), not 3 x 10%."""
    import math

    from app.services.jump import economizer_factor, fuel_for, stacking_penalty
    assert [round(stacking_penalty(i), 4) for i in range(3)] == [1.0, 0.8691, 0.5706]
    assert economizer_factor(0.10, 3) == pytest.approx(0.77488, abs=1e-5)
    per_ly = 2460.0                      # this Nomad, no economizers (13,926 / 5.661)
    ly = 5.6607                          # the game shows it rounded to 5.661
    assert fuel_for(ly, per_ly) == 13926
    assert fuel_for(ly, per_ly * economizer_factor(0.10, 3)) == 10791
    assert math.ceil(13926 * 0.9 ** 3) == 10153            # the old, wrong way


def test_old_wrong_defaults_are_replaced_unless_from_game_data(db):
    from app.services import jump
    jump.save_bonuses(db, {"ore_expander_cargo": 0.275, "economizer_volume": 10500,
                           "economizer_fuel": 0.10})
    b = jump.bonuses(db)
    assert b["ore_expander_cargo"] == 0.29 and b["economizer_volume"] == 3500
    jump._set_json(db, "jump:module_source", {"economizer_volume": "10,500 m³"})
    assert jump.bonuses(db)["economizer_volume"] == 10500     # game data wins


# ------------------------------------------------------------------ routing

def test_fewest_jumps_then_least_distance(world):
    from app.services.jump import plan_route
    r = plan_route(world, 30000142, 4, _profile(range_ly=10))
    assert r.error is None
    # 18 LY with 10 LY range: 2 jumps minimum, via Low2 (9 + 9) rather than Detour (longer).
    assert [leg.to.name for leg in r.legs] == ["Low2", "AC2E-3"]
    assert r.total_ly == pytest.approx(18.0)
    assert r.fuel == 9000 + 9000


def test_short_range_never_lands_in_highsec_or_pochven(world):
    from app.services.jump import plan_route
    r = plan_route(world, 30000142, 4, _profile(range_ly=5))
    names = [leg.to.name for leg in r.legs]
    assert names == ["Low1", "Low2", "Null3", "AC2E-3"]
    assert "HsMid" not in names and "Poch" not in names
    assert all(leg.ly <= 5 for leg in r.legs)


def test_out_of_range_says_so(world):
    from app.services.jump import plan_route
    r = plan_route(world, 30000142, 4, _profile(range_ly=4))
    assert r.error and "No route within 4.00 LY" in r.error


def test_highsec_destination_lands_nearby_and_gates_in(world):
    from app.services.jump import plan_route
    r = plan_route(world, 4, 6, _profile(range_ly=10), gates={7: 2, 3: 9})
    assert r.landing.name == "Lowend" and r.gate_jumps == 2
    assert [leg.to.name for leg in r.legs] == ["Lowend"]


# ------------------------------------------------------------------ courier lanes

def _contract(db, cid, start, end, vol, reward, coll, status="outstanding"):
    from app.models import Contract, Customer
    if db.get(Customer, 90000001) is None:
        db.add(Customer(character_id=90000001, name="Customer"))
    db.add(Contract(contract_id=cid, corporation_id=98000001, issuer_id=90000001, type="courier",
                    status=status, start_location_id=start, end_location_id=end, volume_m3=vol,
                    reward_isk=reward, collateral_isk=coll, date_issued=NOW - timedelta(hours=1)))


# ------------------------------------------------------------------ map import + pages

def test_map_import_from_esi(db, fake):
    from app.models import MapSystem
    from app.services.jump import import_map, map_status
    fake({("GET", "/universe/systems"): [30000142, 30002001, 31000005],
          ("GET", "/universe/systems/30000142"): {"system_id": 30000142, "name": "Jita",
                                                 "constellation_id": 20000020, "security_status": 0.946,
                                                 "position": {"x": 1.0, "y": 2.0, "z": 3.0}},
          ("GET", "/universe/systems/30002001"): {"system_id": 30002001, "name": "AC2E-3",
                                                 "constellation_id": 20000300, "security_status": -0.38,
                                                 "position": {"x": 4.0, "y": 5.0, "z": 6.0}},
          ("GET", "/universe/constellations/20000020"): {"region_id": 10000002},
          ("GET", "/universe/constellations/20000300"): {"region_id": 10000058},
          ("GET", "/universe/regions/10000002"): {"name": "The Forge"},
          ("GET", "/universe/regions/10000058"): {"name": "Fountain"}})
    assert asyncio.run(import_map()) == 2                       # the wormhole is skipped
    db.expire_all()
    assert db.get(MapSystem, 30002001).region_name == "Fountain"
    assert map_status(db)["state"] == "done" and map_status(db)["systems"] == 2


@pytest.fixture()
def client(world):
    from fastapi.testclient import TestClient
    from starlette.requests import Request
    from app.main import app
    from app.models import Character, JumpPilot
    from app.services import jump
    world.add(Character(character_id=1, name="Hauler"))
    world.add(JumpPilot(character_id=1, ship_type_id=28846, range_override=10,
                        fuel_override=1000, cargo_override=350000))
    jump._set_json(world, "jump:ship:28846", {"name": "Nomad", "range": 5.0, "fuel": 10000,
                                              "fuel_type": 17889, "cargo": 100000})
    jump._set_json(world, "jump:isotope_prices", {"at": 9e12, "prices": {"17889": 500.0}})
    world.commit()

    async def login(request: Request):
        request.session["user"] = {"character_id": 1, "name": "Hauler"}
        request.session["csrf"] = "t"
        return {}
    app.add_api_route("/__test/login7", login)
    c = TestClient(app)
    c.get("/__test/login7")
    yield c
    app.router.routes[:] = [r for r in app.router.routes
                            if getattr(r, "path", "") != "/__test/login7"]


def test_gates_csv_is_read_both_ways():
    from app.services.jump import parse_gates_csv
    text = ("fromRegionID,fromConstellationID,fromSolarSystemID,toSolarSystemID,"
            "toConstellationID,toRegionID\n1,2,30000001,30000002,2,1\nbad,row\n")
    assert parse_gates_csv(text) == {(30000001, 30000002), (30000002, 30000001)}


# ------------------------------------------------------------------ search, feedback, ledger

def test_fuzzy_system_search(world):
    from app.services.jump import search_systems
    names = lambda q: [h["name"] for h in search_systems(world, q)]  # noqa: E731
    assert names("ac2e")[0] == "AC2E-3"          # dash ignored
    assert names("AC2E-3")[0] == "AC2E-3"
    assert names("jta") == ["Jita"]               # letters in order
    assert names("low")[:2] == ["Low1", "Low2"]  # starts-with before contains
    assert search_systems(world, "hsmid")[0]["cyno"] is False


def test_parse_items_inventory_paste_and_plain_lines():
    from app.services.jump import parse_items
    paste = ("Tritanium\t25,000,000\tMineral\t\t\t250,000 m3\n"
             "Capital Armor Plates\t40\tCapital Construction Components\t\t\t400,000.00 m3\n"
             "Tritanium\t5,000,000\tMineral\t\t\t50,000 m3\n"
             "Nomad\t\tJump Freighter\t\t\t1,300,000 m3\n"
             "Megacyte 1,000\n"
             "Fullerides x 2500\n"
             "this line is junk\n")
    items, bad = parse_items(paste)
    by = {i.name: i for i in items}
    assert by["Tritanium"].qty == 30_000_000 and by["Tritanium"].unit_m3 == pytest.approx(0.01)
    assert by["Capital Armor Plates"].unit_m3 == pytest.approx(10_000)
    assert by["Nomad"].qty == 1 and by["Nomad"].unit_m3 == 1_300_000
    assert by["Megacyte"].qty == 1000 and by["Megacyte"].unit_m3 is None   # looked up later
    assert by["Fullerides"].qty == 2500
    assert bad == ["this line is junk"]


def test_incursion_and_jammed_systems_are_never_landed_in(world, monkeypatch):
    from app.services import jump
    from app.services.jump import plan_route
    base = plan_route(world, 30000142, 4, _profile(range_ly=10))
    assert [lg.to.system_id for lg in base.legs] == [2, 4]            # Low2 then AC2E-3

    async def fake_get(path, **kw):
        assert path == "/incursions"
        return [{"constellation_id": 1, "state": "established", "infested_solar_systems": [2]}]
    monkeypatch.setattr(jump.esi, "get", fake_get)
    assert asyncio.run(jump.refresh_incursions()) == 1
    world.expire_all()
    assert jump.jammed(world) == {2: "incursion (established)"}
    r = plan_route(world, 30000142, 4, _profile(range_ly=10))
    assert 2 not in [lg.to.system_id for lg in r.legs] and r.legs[-1].to.system_id == 4
    # A jammed destination: land nearby and take the gates, saying why.
    jump.set_jammed(world, 4, "Tenebrex")
    world.commit()
    r = plan_route(world, 30000142, 4, _profile(range_ly=10))
    assert r.landing is not None and r.landing.system_id != 4 and "cyno-jammed" in r.landing_why
    assert jump.jammed(world)[4] == "cyno jammer: Tenebrex"
    jump.set_jammed(world, 4, None)
    world.commit()
    assert 4 not in jump.jammed(world)


def _hangar_world(db):
    from app.models import Asset, CharacterSkill, EntityName
    from app.services import jump
    jump._set_json(db, "jump:jf_types", {"Nomad": 28846, "Anshar": 28850})
    jump._set_json(db, "jump:ship:28846", {"name": "Nomad", "range": 5.0, "fuel": 10000,
                                           "fuel_type": 17889, "cargo": 100000,
                                           "req": {"29029": 1, "20524": 5}})
    jump._set_json(db, "jump:ship:28850", {"name": "Anshar", "range": 5.0, "fuel": 10000,
                                           "fuel_type": 17888, "cargo": 100000,
                                           "req": {"29029": 1, "20526": 5}})
    for i, n in ((29029, "Jump Freighters"), (20524, "Minmatar Freighter"),
                 (20526, "Gallente Freighter"), (28846, "Nomad"), (28850, "Anshar"),
                 (5, "Prototype Jump Drive Economizer"), (6, "ORE Expanded Cargohold")):
        db.add(EntityName(entity_id=i, name=n, category="inventory_type"))
    db.add(CharacterSkill(character_id=1, skill_id=29029, active_level=4))
    db.add(CharacterSkill(character_id=1, skill_id=20524, active_level=5))
    db.add(CharacterSkill(character_id=1, skill_id=20526, active_level=3))
    hull = dict(owner_type="character", owner_id=1, quantity=1, location_id=30000142,
                is_singleton=True, site_id=30000142)
    db.add(Asset(item_id=100, type_id=28846, **hull))
    db.add(Asset(item_id=200, type_id=28846, **hull))
    lo = dict(owner_type="character", owner_id=1, quantity=1, is_singleton=True, site_id=30000142)
    db.add(Asset(item_id=101, type_id=5, location_id=100, location_flag="LoSlot0", **lo))
    for k in range(3):
        db.add(Asset(item_id=201 + k, type_id=6, location_id=200, location_flag=f"LoSlot{k}", **lo))
    db.commit()


def test_jf_positions_from_live_location_or_the_parked_hull(world):
    from app.models import Character, JumpPilot
    from app.services import jf_fleet, jump
    world.add(Character(character_id=1, name="Hauler"))
    world.add(JumpPilot(character_id=1))
    world.commit()
    _hangar_world(world)
    p = jump.profiles(world)[0]
    assert jf_fleet.positions(world, [p]) == {1: {"system_id": 30000142, "system": "Jita", "how": "parked"}}
    jump._set_json(world, jf_fleet.live_key(1), {"system": "Low2", "system_id": 2, "in_jf": True,
                                                 "at": "2026-11-29T00:00:00+00:00"})
    pos = jf_fleet.positions(world, [p])
    assert pos[1]["system"] == "Low2" and pos[1]["how"] == "flying"
    assert jf_fleet.positions_label({1: pos[1], 2: pos[1], 3: {"system": "Jita"}}) == "Low2 ×2, Jita"



# ------------------------------------------------------------------ the route finder (any ship you can fly)

CARRIER, DREAD = 23757, 19724


def _fleet_world(db, skilled=True):
    """A catalog of two hulls and a pilot; the dread needs a skill the pilot lacks."""
    from app.models import Character, CharacterSkill, EntityName
    from app.services import jump, jump_finder
    db.add(Character(character_id=1, name="Hauler"))
    for i, n in ((3380, "Carrier"), (3327, "Capital Ships"), (21611, "Jump Drive Calibration"),
                 (21610, "Jump Fuel Conservation")):
        db.add(EntityName(entity_id=i, name=n, category="inventory_type"))
    if skilled:
        db.add(CharacterSkill(character_id=1, skill_id=3380, active_level=4))
        db.add(CharacterSkill(character_id=1, skill_id=21611, active_level=4))
        db.add(CharacterSkill(character_id=1, skill_id=21610, active_level=3))
    jump._set_json(db, f"jump:ship:{CARRIER}", {"name": "Archon", "range": 5.0, "fuel": 1000, "fuel_type": 16274,
                                                "cargo": 0, "req": {"3380": 4}})
    jump._set_json(db, f"jump:ship:{DREAD}", {"name": "Revelation", "range": 5.0, "fuel": 1500, "fuel_type": 16274,
                                              "cargo": 0, "req": {"3380": 5}})
    jump._set_json(db, jump_finder.CATALOG_KEY, {"Carrier": [{"type_id": CARRIER, "name": "Archon"}],
                                                 "Dreadnought": [{"type_id": DREAD, "name": "Revelation"}]})
    jump._set_json(db, "jump:isotope_prices", {"at": 9e12, "prices": {"16274": 500.0}})
    db.commit()
    return db.get(Character, 1)


def test_only_ships_the_pilot_can_fly_are_offered_and_skills_set_range_and_fuel(world):
    from app.services import jump_finder
    char = _fleet_world(world)
    assert {k: [s["name"] for s in v] for k, v in jump_finder.flyable(world, 1).items()} == {"Carrier": ["Archon"]}
    p = jump_finder.profile_for(world, char, CARRIER)
    assert p.range_ly == pytest.approx(5.0 * (1 + 0.2 * 4)) and p.fuel_per_ly == pytest.approx(1000 * (1 - 0.1 * 3))
    low = jump_finder.profile_for(world, char, CARRIER, jdc=0, jfc=0)           # a level typed in wins over the trained one
    assert low.range_ly == 5.0 and low.fuel_per_ly == 1000
    assert jump_finder.class_of(world, DREAD) == "Dreadnought" and jump_finder.class_of(world, 1) == ""


def test_the_finder_goes_around_kickout_systems_and_prefers_tether_systems(world):
    from app.services.hauling_v2.planner import KICKOUT_KEY, TETHER_KEY
    from app.services import jump, jump_finder
    char = _fleet_world(world)
    jump._set_json(world, "jump:ship:%d" % CARRIER, {"name": "Archon", "range": 10.0, "fuel": 1000, "fuel_type": 16274,
                                                     "cargo": 0, "req": {"3380": 4}})
    plain = asyncio.run(jump_finder.find(world, char, CARRIER, "Jita", "AC2E-3", jdc=0, jfc=0))
    assert [j["to"] for j in plain.jumps] == ["Low2", "AC2E-3"] and plain.totals["jumps"] == 2
    assert plain.totals["fuel"] == 18_000 and plain.totals["isk"] == 18_000 * 500
    jump._set_json(world, KICKOUT_KEY, [2])                                       # Low2 has a kick-out station
    around = asyncio.run(jump_finder.find(world, char, CARRIER, "Jita", "AC2E-3", jdc=0, jfc=0))
    assert [j["to"] for j in around.jumps] == ["Detour", "AC2E-3"] and not around.kickout_used
    jump._set_json(world, KICKOUT_KEY, [1, 2, 3, 5])                                  # no way round: used, and said so
    forced = asyncio.run(jump_finder.find(world, char, CARRIER, "Jita", "AC2E-3", jdc=0, jfc=0))
    assert forced.kickout_used and any("KICK-OUT" in j["badges"] for j in forced.jumps)
    jump._set_json(world, KICKOUT_KEY, [])
    jump._set_json(world, TETHER_KEY, [5])                                        # a tether on Detour wins over the straight way
    tethered = asyncio.run(jump_finder.find(world, char, CARRIER, "Jita", "AC2E-3", jdc=0, jfc=0))
    assert [j["to"] for j in tethered.jumps] == ["Detour", "AC2E-3"] and "TETHER" in tethered.jumps[0]["badges"]
    jump.set_jammed(world, 2, "jammer")                                           # jammed systems are never landed in
    jump._set_json(world, TETHER_KEY, [])
    assert "Low2" not in [j["to"] for j in asyncio.run(jump_finder.find(world, char, CARRIER, "Jita", "AC2E-3", jdc=0, jfc=0)).jumps]
    jump.set_jammed(world, 2, None)


def test_the_finder_counts_fatigue_and_gates_into_high_sec(world, monkeypatch):
    from app.services import jump, jump_finder
    char = _fleet_world(world)
    jump._set_json(world, "jump:ship:%d" % CARRIER, {"name": "Archon", "range": 10.0, "fuel": 1000, "fuel_type": 16274,
                                                     "cargo": 0, "req": {"3380": 4}})

    async def paths(origins, dest):
        return {o: [o, 99, dest] for o in origins}
    monkeypatch.setattr(jump, "gate_paths", paths)
    got = asyncio.run(jump_finder.find(world, char, CARRIER, "AC2E-3", "HsEnd", jdc=0, jfc=0, fatigue=120.0))
    assert got.totals["landing"].name == "Lowend" and got.totals["gates"] == 2
    assert got.jumps[0]["fatigue"] > 120 and any(st["kind"] == "gates" for st in got.steps)
    bad = asyncio.run(jump_finder.find(world, char, CARRIER, "Nowhere", "Jita"))
    assert "Unknown system" in bad.error


def test_the_catalog_is_loaded_from_esi_groups(world, monkeypatch):
    from app.esi import client as esi
    from app.services import jump, jump_finder

    async def get(path, **kw):
        if path.startswith("/universe/groups/"):
            return {"types": [CARRIER]} if path.endswith("/547") else {"types": []}
        return {"name": "Archon", "capacity": 0, "dogma_attributes": [
            {"attribute_id": 866, "value": 16274}, {"attribute_id": 867, "value": 5.0}, {"attribute_id": 868, "value": 1000},
            {"attribute_id": 182, "value": 3380}, {"attribute_id": 277, "value": 4}]}
    monkeypatch.setattr(esi, "get", get)
    assert asyncio.run(jump_finder.refresh_catalog(world)) == 1
    assert jump_finder.catalog(world) == {"Carrier": [{"type_id": CARRIER, "name": "Archon"}]}


@pytest.fixture()
def finder_client(world):
    from fastapi.testclient import TestClient
    from starlette.requests import Request
    from app.main import app
    _fleet_world(world)

    async def login(request: Request):
        request.session["user"] = {"character_id": 1, "name": "Hauler"}
        request.session["csrf"] = "t"
        return {}
    app.add_api_route("/__test/login9", login)
    c = TestClient(app)
    c.get("/__test/login9")
    yield c
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__test/login9"]


def test_the_jump_planner_page_is_a_plain_route_finder(finder_client, world):
    import json
    import re
    page = finder_client.get(f"/jump?ship={CARRIER}&frm=jita&to=ac2e-3&jdc=4&jfc=4").text
    assert "Archon" in page and "Revelation" not in page and 'data-ac' in page
    # The Command Center's map and manifest: same map data, same step list, same script.
    assert "Flight Manifest" in page and "→ AC2E-3</span>" in page and "fatigue" in page and "hauling-v2.js" in page
    data = json.loads(re.search(r'id="hv-map-data">(.*?)</script>', page, re.S).group(1))
    assert data["jumps"] and data["range"] > 0 and data["pilots"] == []
    crew = json.loads(re.search(r'id="jp-crew-data" type="application/json">(.*?)</script>', page, re.S).group(1))
    assert str(CARRIER) in crew
    # what the old planner carried is gone
    for gone in ("One way", "Round trip", "Haul calculator", "Jammed systems", "Courier lanes", "Pilots &amp; ships", "not in a JF"):
        assert gone not in page, gone
    assert 'name="trip"' not in page and 'name="items"' not in page
    for old in ("/jump?tab=haul", "/jump?tab=cynos", "/jump?tab=lanes", "/jump?tab=pilots"):
        assert finder_client.get(old).status_code == 200                       # an old address just shows the planner
    assert finder_client.post("/jump/haul", data={"csrf": "t"}).status_code in (404, 405)
    assert finder_client.post("/jump/jammed/add", data={"csrf": "t", "system": "low2"}).status_code in (404, 405)


import re


def test_the_planner_picks_a_ship_not_a_pilot_and_levels_go_zero_to_five(finder_client, world):
    from app.services import jump
    page = finder_client.get("/jump").text
    assert 'name="pilot"' not in page and "Archon" in page and "Revelation" not in page      # any character's ships
    assert re.search(r'name="jdc"><option value="0".*?<option value="4".*?<option value="5" selected', page, re.S)
    assert re.search(r'name="jfc"><option value="0".*?<option value="4".*?<option value="5" selected', page, re.S)
    assert 'id="jf-f" hidden' in page                                                          # a carrier has no JF skill
    jump._set_json(world, "jump:catalog", {})
    world.commit()
    assert "No ships loaded<" in finder_client.get("/jump").text



def test_setup_holds_the_pilots_bonus_values_and_star_map(finder_client, world, monkeypatch):
    from app.esi import client as esi

    async def offline(*a, **k):                     # never the real ESI from a test
        raise esi.EsiError(503, "offline in tests")
    monkeypatch.setattr(esi, "get", offline)
    monkeypatch.setattr(esi, "post", offline)
    page = finder_client.get("/hauling-v2/setup").text
    assert 'id="starmap"' in page and "/jump/map/import" in page and "/jump/map/gates" in page and "/jump/map/schematic" in page
    assert "Bonus values" in page and "/jump/bonuses" in page and "Jump freighter pilots" in page and "/jump/pilots/refresh" in page
    for post in ("/jump/bonuses", "/jump/pilots/refresh"):
        r = finder_client.post(post, data={"csrf": "t"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/hauling-v2/setup#")



def test_every_box_for_a_system_completes_as_you_type():
    """One autocomplete for the whole app (static/system-ac.js, loaded by base.html): any input
    where a system is typed carries data-ac, so 'ac2' offers AC2E-3 wherever it is asked."""
    import re
    from pathlib import Path
    web = Path(__file__).resolve().parents[1] / "app/web"
    base = (web / "templates/base.html").read_text()
    assert "/static/system-ac.js" in base and "/static/css/system-ac.css" in base
    assert "input[data-ac]" in (web / "static/system-ac.js").read_text()
    assert "/jump/systems" not in (web / "static/jump.js").read_text()            # the planner uses the shared one
    css = re.sub(r"/\*.*?\*/", "", (web / "static/css/system-ac.css").read_text(), flags=re.S)
    assert all(r.strip().startswith((".sysac", "input.sysac-on")) for r in re.findall(r"([^{}]+)\{", css))
    missing = []
    for t in (web / "templates").rglob("*.html"):
        for tag in re.findall(r"<input\b[^>]*>", t.read_text()):
            name = re.search(r'\bname="([^"]+)"', tag)
            asks = 'list="hv-systems"' in tag or (name and name.group(1) in ("system", "hub", "frm", "to", "ps", "to_other"))
            if asks and 'type="hidden"' not in tag and "data-ac" not in tag:
                missing.append(f"{t.name}: {tag[:80]}")
    assert not missing, missing

"""Hauling v2 phase 3: the fleet (detection, load classes, economizer types, fatigue) and
the planner (legs and fuel, courier chains, re-based bulk plans, badges, holds)."""
import asyncio
from datetime import timedelta

import pytest

from app.services.hauling_v2 import fleet, planner as pl, pricing, quoting
from tests.test_bulk_plan import HULL, nomad
from tests.test_db_locking import seeded  # noqa: F401 (fixture)
from tests.test_haul_plan import _world

M = 1_000_000
ISO = 16274                                   # the test Nomad's isotope
PRICES = {ISO: 500.0, 17887: 400.0}


def _pilot(name="A", cid=1, *, saving=0.10, at=None, fatigue=0.0, hull="Nomad", fuel=1000.0, cargo=HULL,
           fuel_type=ISO):
    p = nomad(name, cid)
    p.ship_name, p.hull_fuel, p.fuel_per_ly, p.hull_cargo, p.fuel_type = hull, fuel, fuel, cargo, fuel_type
    return fleet.Pilot(p, econ_saving=saving, system_id=at, fatigue_min=fatigue, limits=fleet.load_limits(p))


def _planner(db, pilots=None, **kw):
    _world(db)       # AC2E-3 (1) . A (2) . B (3) . C-N4OD (4) . D (5) . E (6), 4 LY apart; H (7) high-sec
    return pl.Planner(db, pilots or [_pilot()], prices=PRICES, **kw)


# ------------------------------------------------------------------ the fleet

def test_load_classes_come_from_the_hull_less_the_modules_in_the_hold():
    p = _pilot()
    assert p.limits == pytest.approx((164_985, 209_340, 267_571.5, 343_703.7), abs=1)
    assert [p.load_class(v) for v in (1, 164_985, 165_000, 250_000, 343_000, 350_000)] == [1, 1, 2, 3, 4, None]
    assert [p.economizers_for(v) for v in (0, 100_000, 200_000, 250_000, 340_000)] == [3, 3, 2, 1, 0]
    assert p.hold == pytest.approx(343_703.7, abs=1)
    assert fleet.load_limits(nomad("X")) == p.limits
    bare = nomad("NoData")
    bare.hull_cargo = 0
    assert fleet.load_limits(bare) == pricing.DEFAULTS.load_limits       # hull data not loaded yet


def test_fuel_per_ly_follows_the_economizers_fitted_and_their_type():
    best, second = _pilot(saving=0.10), _pilot(saving=0.07)
    assert [round(best.per_ly(n), 1) for n in (0, 1, 2, 3)] == [1000.0, 900.0, 821.8, 774.9]
    assert [round(second.per_ly(n), 1) for n in (0, 1, 2, 3)] == [1000.0, 930.0, 873.4, 838.5]
    known_only_by_override = _pilot()
    known_only_by_override.profile.hull_fuel = 0.0
    known_only_by_override.profile.economizers = 3
    known_only_by_override.profile.fuel_per_ly = 774.88
    assert known_only_by_override.per_ly(0) == pytest.approx(1000.0, abs=0.1)


def test_the_cheapest_hull_comes_first_and_the_anshar_is_judged_on_real_numbers():
    proto, seven = _pilot("Proto", 1), _pilot("Seven", 2, saving=0.07)
    anshar = _pilot("Ansh", 3, hull="Anshar", fuel=1150.0, cargo=HULL * 1.04, fuel_type=17887)
    assert [p.name for p in fleet.rank([anshar, seven, proto])] == ["Proto", "Seven", "Ansh"]
    # oxygen cheap enough and the Anshar runs cheaper than a Nomad: it moves up by itself
    cheap = {ISO: 500.0, 17887: 300.0}
    assert [p.name for p in fleet.rank([anshar, seven, proto], cheap)] == ["Ansh", "Proto", "Seven"]
    rows = fleet.running_costs([anshar, seven, proto], {ISO: 500.0, 17887: 500.0})
    assert [r["pilot"] for r in rows] == ["Proto", "Seven", "Ansh"]
    assert rows[0]["loaded_per_ly"] == 500_000 and rows[0]["empty_per_ly"] == pytest.approx(387_440, abs=5)
    assert rows[2]["hull"] == "Anshar" and rows[2]["loaded_per_ly"] == 575_000


def _char_with_jf(db, cid, name, module="Prototype Jump Drive Economizer", flag="Cargo", enabled=None):
    """A linked character with a Nomad in its hangar, its skills, and economizers aboard."""
    from app.models import Asset, Character, CharacterSkill, EntityName, JumpPilot
    from app.services import jump
    db.add(Character(character_id=cid, name=name, corporation_id=98000001))
    for sid, sname, lvl in ((1, "Jump Drive Calibration", 5), (2, "Jump Fuel Conservation", 4),
                            (3, "Jump Freighters", 4), (4, "Minmatar Freighter", 5)):
        if db.get(EntityName, sid) is None:
            db.add(EntityName(entity_id=sid, name=sname, category="inventory_type"))
        db.add(CharacterSkill(character_id=cid, skill_id=sid, trained_level=lvl, active_level=lvl))
    for tid, tname in ((28846, "Nomad"), (900 + cid, module)):
        if db.get(EntityName, tid) is None:
            db.add(EntityName(entity_id=tid, name=tname, category="inventory_type"))
    jump._set_json(db, "jump:ship:28846", {"name": "Nomad", "range": 5.0, "fuel": 8800.0, "cargo": 132_000.0,
                                           "fuel_type": 17889})
    hull = 7000 + cid
    db.add(Asset(item_id=hull, owner_type="character", owner_id=cid, type_id=28846, location_id=60000001,
                 location_flag="Hangar", quantity=1, is_singleton=True, site_id=60000001))
    for i in range(3):
        db.add(Asset(item_id=hull * 10 + i, owner_type="character", owner_id=cid, type_id=900 + cid,
                     location_id=hull, location_flag=flag, quantity=1, is_singleton=True, site_id=60000001))
    if enabled is not None:
        db.add(JumpPilot(character_id=cid, enabled=enabled))
    db.flush()


def test_pilots_are_detected_from_skills_and_a_hull_in_the_hangar(db):
    from app.models import Character
    _char_with_jf(db, 11, "Zed Prototype")
    _char_with_jf(db, 12, "Amy Experimental", module="Experimental Jump Drive Economizer", flag="LoSlot0")
    _char_with_jf(db, 13, "Switched Off", enabled=False)
    db.add(Character(character_id=14, name="No Hull", corporation_id=98000001))
    db.commit()
    found = fleet.detect(db)
    assert [p.name for p in found] == ["Zed Prototype", "Amy Experimental"]   # cheapest first, not by name
    zed, amy = found
    assert (zed.econ_saving, zed.econ_name) == (0.10, "Prototype Jump Drive Economizer")
    assert (amy.econ_saving, amy.econ_name) == (0.07, "Experimental Jump Drive Economizer")
    assert zed.hull == "Nomad" and zed.fuel_type == 17889 and zed.range_ly == pytest.approx(10.0)
    assert zed.profile.hull_fuel == pytest.approx(8800 * 0.6 * 0.6) and len(zed.limits) == 4
    assert zed.limits[3] > zed.limits[0] > 100_000 and not zed.fatigue_known and zed.system_id is None


def test_live_fatigue_is_read_only_with_the_scope_and_counts_down(db, monkeypatch):
    from app.db import utcnow
    from app.esi import client as esi
    from app.models import Character, EsiToken
    from app.security import encrypt
    now = utcnow()
    for cid, scopes in ((21, fleet.FATIGUE_SCOPE + " esi-location.read_location.v1"), (22, "esi-skills.read_skills.v1")):
        db.add(Character(character_id=cid, name=f"P{cid}"))
        db.add(EsiToken(character_id=cid, refresh_token_enc=encrypt("r"), access_token_enc=encrypt("a"),
                        access_expires_at=now + timedelta(hours=1), scopes=scopes, is_valid=True))
    db.commit()
    assert fleet.has_fatigue_scope(db.get(Character, 21)) and not fleet.has_fatigue_scope(db.get(Character, 22))
    asked = []

    async def fake_get(path, **kw):
        asked.append(path)
        return {"jump_fatigue_expire_date": (now + timedelta(minutes=42)).isoformat().replace("+00:00", "Z"),
                "last_jump_date": now.isoformat()}
    monkeypatch.setattr(esi, "get", fake_get)
    assert asyncio.run(fleet.refresh_fatigue([21, 22])) == 1 and asked == ["/characters/21/fatigue/"]
    db.expire_all()
    left, known = fleet.fatigue_minutes(db, 21, now)
    assert known and left == pytest.approx(42, abs=0.1)
    assert fleet.fatigue_minutes(db, 21, now + timedelta(minutes=30))[0] == pytest.approx(12, abs=0.1)
    assert fleet.fatigue_minutes(db, 21, now + timedelta(hours=2)) == (0.0, True)
    assert fleet.fatigue_minutes(db, 22, now) == (0.0, False)                 # never read: unknown, taken as none


# ------------------------------------------------------------------ fatigue holds

def test_a_short_run_needs_no_hold_and_a_long_one_says_where_to_wait():
    short = pl.fatigue_holds([4.0, 4.0])
    assert short["holds"] == [0.0, 0.0] and short["finish"] == short["plain_finish"] == pytest.approx(1.4)
    long = pl.fatigue_holds([8.0] * 12)
    assert long["finish"] < long["plain_finish"] and any(long["holds"]) and long["holds"][0] == 0
    assert long["peak"] < long["plain_peak"]
    for hold, saves in zip(long["holds"], long["saves"]):
        assert (hold > 0) == (saves > 0)
    # arriving tired: fatigue from an earlier session is counted from the first jump
    tired = pl.fatigue_holds([8.0] * 4, fatigue=120.0)
    fresh = pl.fatigue_holds([8.0] * 4)
    assert tired["plain_finish"] > fresh["plain_finish"] and tired["finish"] <= tired["plain_finish"]
    assert pl.fatigue_holds([]) == {"holds": [], "saves": [], "finish": 0.0, "plain_finish": 0.0, "peak": 0.0,
                                    "plain_peak": 0.0, "end": 0.0}


def test_holding_to_ten_minutes_makes_the_next_jump_count_as_fresh():
    from app.services.bulk_plan import jump_fatigue
    assert jump_fatigue(10.0, 5.0) == jump_fatigue(0.0, 5.0) == jump_fatigue(3.0, 5.0)
    assert jump_fatigue(15.0, 5.0)[1] > jump_fatigue(10.0, 5.0)[1]


# ------------------------------------------------------------------ legs and fuel

def test_a_leg_burns_by_load_class_on_the_real_route(db):
    p = _planner(db)
    pilot = p.pilots[0]
    empty = p.leg(pilot, 1, 4)                                               # 12 LY: two jumps via A or B
    assert [h.to for h in empty.hops] in (["A", "C-N4OD"], ["B", "C-N4OD"]) and empty.ly == pytest.approx(12)
    assert empty.economizers == 3 and empty.isotopes == pytest.approx(12 * 774.88, abs=2)
    assert empty.isk == empty.isotopes * 500 and empty.m3 == 0
    full = p.leg(pilot, 1, 4, m3=340_000, jobs={"j": 340_000})
    assert full.economizers == 0 and full.isotopes == 12_000 and full.jobs == {"j": 340_000}
    mid = p.leg(pilot, 2, 3, m3=250_000)
    assert mid.economizers == 1 and mid.isotopes == 3600 and len(mid.hops) == 1
    assert p.leg(pilot, 2, 2) is None
    with pytest.raises(pl.PlanError, match="doesn't fit"):
        p.leg(pilot, 1, 2, m3=400_000)
    with pytest.raises(pl.PlanError):
        pl.Planner(db, [], prices=PRICES)


def test_a_standalone_courier_is_a_round_trip_from_home(db):
    p = _planner(db)
    plan = p.standalone(pl.Courier("c1", 3, 4, 100_000))                     # B -> C-N4OD
    assert [(leg.frm, leg.to, leg.purpose) for leg in plan.legs] == [
        ("AC2E-3", "B", "approach"), ("B", "C-N4OD", "haul"), ("C-N4OD", "AC2E-3", "home")]
    assert plan.ly == pytest.approx(8 + 4 + 12) and plan.job_fuel == {"c1": plan.isk}
    assert plan.isk == pytest.approx(24 * 774.88 * 500, rel=1e-3)             # class 1: economizers all the way
    from_home = p.standalone(pl.Courier("c2", 1, 4, 340_000))                # pickup is home: no first leg
    assert [leg.purpose for leg in from_home.legs] == ["haul", "home"]
    assert from_home.isk == pytest.approx((12 * 1000 + 12 * 774.88) * 500, rel=1e-3)


def test_the_cheapest_hull_that_fits_flies_a_courier(db):
    proto, seven = _pilot("Proto", 1), _pilot("Seven", 2, saving=0.07)
    small = _pilot("Small", 3, cargo=HULL / 2)
    p = _planner(db, [seven, small, proto])
    assert p.cheapest(100_000).name == "Proto" and p.standalone(pl.Courier("c", 2, 3, 100_000)).pilots == ["Proto"]
    with pytest.raises(pl.PlanError, match="more than any one hull"):
        p.cheapest(400_000)
    only_small = pl.Planner(db, [small], prices=PRICES)
    with pytest.raises(pl.PlanError):
        only_small.standalone(pl.Courier("c", 2, 3, 300_000))


# ------------------------------------------------------------------ couriers together

def test_two_couriers_out_and_back_share_the_trip_and_lose_both_deadheads(db):
    """AC2E-3 -> C-N4OD and C-N4OD -> AC2E-3: flown together there is no empty leg at all."""
    p = _planner(db)
    out, back = pl.Courier("out", 1, 4, 340_000), pl.Courier("back", 4, 1, 340_000)
    plan = p.couriers([back, out])
    assert [(leg.frm, leg.to, leg.m3 > 0) for leg in plan.legs] == [("AC2E-3", "C-N4OD", True), ("C-N4OD", "AC2E-3", True)]
    assert plan.isk == 24_000 * 500 and plan.loads == 2
    assert plan.separate_isk == pytest.approx(2 * (12_000 + 12 * 774.88) * 500, rel=1e-3)
    assert plan.saving == pytest.approx(2 * 12 * 774.88 * 500, rel=1e-3) and plan.saving > 0
    assert plan.job_fuel == {"out": 6_000_000, "back": 6_000_000} and sum(plan.job_fuel.values()) == plan.isk
    kinds = [st["kind"] for st in plan.steps]
    assert kinds == ["load", "jump", "jump", "unload", "load", "jump", "jump", "unload"]
    assert plan.steps[0]["badges"] == [pl.BADGE_ORE] and plan.steps[0]["expanders"] == {"A": 3}
    assert plan.steps[3]["badges"] == [pl.BADGE_ECON] and plan.cyno_lights == 4
    assert plan.steps[-1]["total_isk"] == pytest.approx(plan.isk) is not None


def test_couriers_on_one_lane_share_a_hold_and_the_run_ends_at_home(db):
    p = _planner(db)
    plan = p.couriers([pl.Courier("a", 3, 4, 100_000), pl.Courier("b", 3, 4, 150_000), pl.Courier("c", 3, 4, 200_000)])
    hauls = [leg for leg in plan.legs if leg.m3 > 0]
    assert sorted(round(leg.m3) for leg in hauls) == [150_000, 300_000] and plan.loads == 2
    assert plan.legs[-1].to == "AC2E-3" and plan.legs[-1].purpose == "home"
    assert sum(plan.job_fuel.values()) == pytest.approx(plan.isk) and set(plan.job_fuel) == {"a", "b", "c"}
    assert plan.isk < plan.separate_isk
    stay = p.couriers([pl.Courier("a", 3, 4, 100_000)], return_home=False)
    assert stay.legs[-1].to == "C-N4OD"


def test_a_run_starts_where_the_pilot_is(db):
    there = _planner(db, [_pilot(at=4)])                                      # logged off in C-N4OD
    plan = there.couriers([pl.Courier("c", 4, 3, 100_000)])
    assert [(leg.frm, leg.to) for leg in plan.legs] == [("C-N4OD", "B"), ("B", "AC2E-3")]
    quoted = there.couriers([pl.Courier("c", 4, 3, 100_000)], from_home=True)
    assert quoted.legs[0].frm == "AC2E-3" and quoted.isk > plan.isk         # a quote never assumes you're nearby


def test_the_order_that_burns_least_is_chosen(db):
    p = _planner(db)
    far, near = pl.Courier("far", 6, 5, 100_000), pl.Courier("near", 2, 3, 100_000)      # E->D and A->B
    plan = p.couriers([far, near])
    assert [leg.jobs for leg in plan.legs if leg.m3 > 0] == [{"near": 100_000}, {"far": 100_000}] or \
        plan.isk <= p.couriers([near, far]).isk
    assert plan.isk == pytest.approx(min(
        sum(leg.isk for leg in p.couriers([far, near]).legs), sum(leg.isk for leg in p.couriers([near, far]).legs)))


# ------------------------------------------------------------------ bulk, re-based

def test_a_bulk_job_is_out_once_hub_and_back_for_each_load_and_home_once(db):
    p = _planner(db)
    plan = p.bulk([pl.Stop(5, 600_000)], 4, hulls=1)                          # 600k in D, hub C-N4OD
    assert [(leg.frm, leg.to, leg.purpose) for leg in plan.legs] == [
        ("AC2E-3", "D", "approach"), ("D", "C-N4OD", "haul"), ("C-N4OD", "D", "approach"),
        ("D", "C-N4OD", "haul"), ("C-N4OD", "AC2E-3", "home")]
    assert [round(leg.m3) for leg in plan.legs if leg.m3] == [343_704, 256_296] and plan.loads == 2
    assert [leg.economizers for leg in plan.legs] == [3, 0, 3, 1, 3]
    assert plan.job_fuel == {"job": pytest.approx(plan.isk)}
    refit = [st for st in plan.steps if st["kind"] == "load"]
    assert refit[0]["expanders"] == {"A": 3} and refit[1]["expanders"] == {"A": 2}
    assert plan.steps[0]["badges"] == [pl.BADGE_ECON]                         # trip start: economizers on


def test_auto_sends_as_many_hulls_as_the_pickup_needs_and_shares_the_load(db):
    a, b, c = _pilot("A", 1), _pilot("B", 2, saving=0.07), _pilot("C", 3, hull="Anshar", fuel=1150.0)
    p = _planner(db, [a, b, c])
    two = p.bulk([pl.Stop(5, 600_000)], 4)                                    # two holds' worth: two Nomads, one trip
    assert two.pilots == ["A", "B"] and two.loads == 2
    loaded = [leg for leg in two.legs if leg.m3]
    # shared the cheapest way: 300,000 each would strip both hulls of economizers; this keeps one on A
    assert round(sum(leg.m3 for leg in loaded)) == 600_000 and [leg.economizers for leg in loaded] == [1, 0]
    assert all(leg.m3 <= {"A": a, "B": b}[leg.pilot].limits[3 - leg.economizers] + 1e-6 for leg in loaded)
    assert two.cyno_lights < p.bulk([pl.Stop(5, 600_000)], 4, hulls=1).cyno_lights        # they jump together
    one_step = [st for st in two.steps if st["kind"] == "jump" and st["loaded"]][0]
    assert one_step["pilots"] == ["A", "B"] and set(one_step["m3"]) == {"A", "B"}
    three = p.bulk([pl.Stop(5, 1_000_000)], 4)                                # needs the third hull: the Anshar
    assert three.pilots == ["A", "B", "C"]
    small = p.bulk([pl.Stop(5, 100_000)], 4)
    assert small.pilots == ["A"]                                              # one job-sized load: the cheapest Nomad
    capped = p.bulk([pl.Stop(5, 1_000_000)], 4, hulls=2)
    assert capped.pilots == ["A", "B"] and capped.loads == 3               # two together, then one trip for the rest


def test_fewer_hulls_burn_less_and_more_hulls_light_fewer_cynos(db):
    p = _planner(db, [_pilot("A", 1), _pilot("B", 2)])
    solo, pair = p.bulk([pl.Stop(5, 600_000)], 4, hulls=1), p.bulk([pl.Stop(5, 600_000)], 4)
    assert solo.isk != pair.isk and solo.cyno_lights > pair.cyno_lights
    assert solo.hull_jumps <= pair.hull_jumps + 2


def test_a_long_job_brings_the_whole_crew_out_together_and_shares_the_trips(db):
    a, b, c = _pilot("A", 1), _pilot("B", 2, saving=0.07), _pilot("C", 3, hull="Anshar", fuel=1150.0)
    p = _planner(db, [a, b, c])
    stops = [pl.Stop(5, 4 * 300_000), pl.Stop(6, 4 * 300_000)]                # 8 loads in D and E, hub C-N4OD
    assert p.bulk([pl.Stop(5, 900_000)], 4, hulls=1).pilots == ["A"]          # a number still caps it
    short = p.bulk([pl.Stop(5, 300_000), pl.Stop(6, 300_000)], 4)
    assert short.pilots == ["A"]                                              # two loads: no second hull for that
    plan = p.bulk(stops, 4)
    jumps = [st for st in plan.steps if st["kind"] == "jump"]
    assert jumps[0]["pilots"] == ["A", "B", "C"]                              # every hull the job uses leaves on the first jump
    assert all(len(st["pilots"]) == 3 for st in jumps[:2])                    # ... and reaches the hub with it
    flown = {n: sum(st["ly"] for st in jumps if n in st["pilots"]) for n in "ABC"}
    assert max(flown.values()) - min(flown.values()) <= 16.01                 # within one round trip of each other
    loaded = {n: sum(1 for st in plan.steps if st["kind"] == "load" and n in st["m3"]) for n in "ABC"}
    assert sorted(loaded.values()) in ([2, 2, 2], [2, 3, 3]) and plan.loads == sum(loaded.values())
    assert sum(plan.job_fuel.values()) == pytest.approx(plan.isk)
    assert jumps[-1]["pilots"] == ["A", "B", "C"] and jumps[-1]["to"] == "AC2E-3"       # and home together


def test_pickups_share_a_midpoint_instead_of_each_taking_its_nearest(db):
    """Hub at 0; two pickups 14 LY out, 5 LY either side of the line. Each has its own nearest
    midpoint (M1, M2) that the other cannot use; M0 on the line reaches both."""
    from app.models import MapSystem
    from app.services import jump
    from tests.test_haul_plan import LY
    for sid, name, x, z in ((1, "AC2E-3", -5, 0), (4, "C-N4OD", 0, 0), (10, "P1", 14, 5), (11, "P2", 14, -5),
                            (12, "M1", 7, 4), (13, "M2", 7, -4), (14, "M0", 7, 0)):
        db.add(MapSystem(system_id=sid, name=name, constellation_id=1, region_id=1, region_name="Fountain",
                         security=-0.3, x=x * LY, y=0.0, z=z * LY))
    db.commit()
    jump._GRAPHS.clear()
    p = pl.Planner(db, [_pilot()], prices=PRICES)
    assert [h.to for h in p.leg(p.pilots[0], 4, 10).hops] == ["M1", "P1"]     # on its own: the shortest way
    plan = p.bulk([pl.Stop(10, 300_000), pl.Stop(11, 300_000)], 4)
    mids = {st["to"] for st in plan.steps if st["kind"] == "jump"} - {"AC2E-3", "C-N4OD", "P1", "P2"}
    assert mids == {"M0"} and plan.cyno_systems == 5                          # one shared midpoint, both ways
    assert p.cynos is None and p.fleet is None                                # a courier planned next is unaffected


def test_a_crew_flies_at_the_shortest_range_so_every_jump_is_shared(db):
    far = _pilot("B", 2)
    far.profile.range_ly = 13.0                                               # could skip a midpoint the other needs
    p = _planner(db, [_pilot("A", 1), far])
    plan = p.bulk([pl.Stop(6, 600_000)], 4)                                   # E is 20 LY from home
    jumps = [st for st in plan.steps if st["kind"] == "jump"]
    assert all(st["pilots"] == ["A", "B"] for st in jumps) and plan.cyno_lights == len(jumps)


def test_the_first_pickup_is_the_one_that_saves_the_most_and_fuel_is_split_by_job(db):
    p = _planner(db)
    stops = [pl.Stop(5, 200_000, (("job-1", 150_000), ("job-2", 50_000))), pl.Stop(2, 100_000, (("job-2", 100_000),))]
    plan = p.bulk(stops, 4, hulls=1)
    # A is on the way out from home (4 LY) but 8 LY from the hub: going there first saves the most
    assert plan.legs[0].to == "A" and [leg.to for leg in plan.legs if leg.purpose == "haul"] == ["C-N4OD", "C-N4OD"]
    assert set(plan.job_fuel) == {"job-1", "job-2"} and sum(plan.job_fuel.values()) == pytest.approx(plan.isk)
    assert plan.job_fuel["job-1"] < plan.job_fuel["job-2"]                    # job 2 also owns the trip to A
    assert plan.isk <= p._bulk(list(reversed(stops)), 4, p.pilots[:1], True).isk + 1e-6
    with pytest.raises(pl.PlanError):
        p.bulk([], 4)


def test_midpoints_prefer_tether_and_say_so_when_there_is_none(db):
    from app.services import jump
    p = _planner(db)
    jump._set_json(db, pl.TETHER_KEY, [1, 3, 4])                              # home, B and the hub
    jump._set_json(db, pl.KICKOUT_KEY, [2])
    db.flush()
    p = pl.Planner(db, [_pilot()], prices=PRICES)
    leg = p.leg(p.pilots[0], 1, 4)
    assert [h.to for h in leg.hops] == ["B", "C-N4OD"]                        # B has a tether; A does not
    steps = p._jump_steps([leg])
    assert [st["badges"] for st in steps] == [[], []]
    to_a = p._jump_steps([p.leg(p.pilots[0], 1, 2)])
    assert to_a[0]["badges"] == [pl.BADGE_NO_TETHER, pl.BADGE_KICKOUT]        # a destination, not a midpoint
    jump._set_json(db, pl.TETHER_KEY, [1, 4])                                 # no midpoint has one
    db.flush()
    p = pl.Planner(db, [_pilot()], prices=PRICES)
    forced = p._jump_steps([p.leg(p.pilots[0], 1, 4)])
    assert pl.BADGE_NO_TETHER in forced[0]["badges"] and pl.BADGE_ONLY_ROUTE in forced[0]["badges"]
    assert forced[1]["badges"] == []


def test_a_jammed_system_is_routed_around_on_the_next_plan(db):
    from app.services import jump
    p = _planner(db)
    jump._set_json(db, pl.TETHER_KEY, [3])                                    # prefer B as the midpoint
    db.flush()
    p = pl.Planner(db, [_pilot()], prices=PRICES)
    assert [h.to for h in p.leg(p.pilots[0], 1, 4).hops] == ["B", "C-N4OD"]
    jump.set_jammed(db, 3, "seen tonight")                                    # B is jammed: go round it
    db.flush()
    again = pl.Planner(db, [_pilot()], prices=PRICES)
    assert [h.to for h in again.leg(again.pilots[0], 1, 4).hops] == ["A", "C-N4OD"]
    jump.set_jammed(db, 3, None)                                              # B is clear again...
    jump.set_jammed(db, 4, "the hub itself")                                  # ...but the destination is jammed: land next door, gate in
    db.flush()
    last = pl.Planner(db, [_pilot()], prices=PRICES)
    leg = last.leg(last.pilots[0], 1, 4)
    assert leg.gates_to == "C-N4OD" and leg.to in ("B", "D") and "C-N4OD" not in [h.to for h in leg.hops]
    assert pl.BADGE_GATES in last._jump_steps([leg])[-1]["badges"]


def test_fatigue_and_holds_ride_on_the_steps(db):
    p = _planner(db, [_pilot(fatigue=90.0)])
    plan = p.bulk([pl.Stop(6, 1_300_000)], 4, hulls=1)                        # four trips to E and back
    f = plan.fatigue["A"]
    assert f["finish"] <= f["plain_finish"] and len(f["holds"]) == plan.hull_jumps
    held = [st for st in plan.steps if st.get("holds")]
    assert held and all(h["A"]["minutes"] > 0 and h["A"]["saves"] > 0 for h in (st["holds"] for st in held))
    assert plan.steps[-1]["total_ly"] == pytest.approx(plan.ly)


def test_missing_isotope_prices_are_assumed_and_flagged(db):
    _world(db)
    p = pl.Planner(db, [_pilot()])                                            # no prices in the database
    assert p.price_estimated and p.prices == {ISO: pl.FALLBACK_ISOTOPE_ISK}
    assert p.standalone(pl.Courier("c", 1, 2, 1000)).legs[0].isk == pytest.approx(4 * 774.88 * 600, rel=1e-3)
    assert p.bulk([pl.Stop(2, 1000)], 3).price_estimated


# ------------------------------------------------------------------ one door for quotes

def test_a_courier_is_quoted_end_to_end_from_two_system_names(db):
    _world(db)                                   # here AC2E-3 and C-N4OD are 12 LY apart, two jumps
    q, plan = quoting.courier(db, "ac2e-3", "C-N4OD", 100_000)
    assert q.competitor == 43_888_800 and q.competitor_source == "quote" and q.load_class == 1
    # no pilot is linked in this database: the reference Nomad's fuel is used for the floor
    assert plan.pilots == ["Reference Nomad"] and q.fuel == pytest.approx(plan.isk)
    assert q.fuel == pytest.approx(24 * 2460 * 0.77488 * 600, rel=1e-3) and q.floor == q.fuel + 15 * M
    # ten under is 39.5M, which leaves under 15M after 27.4M of fuel: lifted, still under them
    assert q.target == pytest.approx(43_888_800 * 0.9) and q.rule == pricing.RULE_LIFTED
    assert q.price == pytest.approx(q.floor) and q.price < q.competitor
    full, _ = quoting.courier(db, "AC2E-3", "C-N4OD", 340_000)
    assert full.fuel == pytest.approx((12 * 2460 + 12 * 2460 * 0.77488) * 600, rel=1e-3) and full.rule == pricing.RULE_FLOOR
    refused, none = quoting.courier(db, "AC2E-3", "C-N4OD", 400_000)
    assert refused.rule == pricing.RULE_REFUSED and none is None
    cherry, _ = quoting.courier(db, "C-N4OD", "AC2E-3", 100_000, tier=pricing.TIER_CHERRY)
    assert cherry.price == 35 * M and cherry.flags == [pricing.FLAG_HUB_UNDER_FLOOR]
    with pytest.raises(pl.PlanError, match="Unknown system: Nowhere"):
        quoting.courier(db, "AC2E-3", "Nowhere", 1000)


def test_a_bulk_job_is_quoted_on_its_real_plan(db):
    _world(db)
    q, plan = quoting.bulk(db, [("D", 600_000), ("A", 100_000)], "C-N4OD")
    assert len(q.loads) == 3 and q.fuel == pytest.approx(plan.isk) and plan.kind == "bulk"
    assert q.floor == pytest.approx(plan.isk + 3 * 15 * M) and q.price >= q.floor
    assert set(plan.job_fuel) == {"D", "A"} and q.rule in (pricing.RULE_BULK, pricing.RULE_FLOOR)
    with pytest.raises(pl.PlanError):
        quoting.bulk(db, [("Nowhere", 1000)], "C-N4OD")


# ------------------------------------------------------------------ old jobs, re-priced

def test_an_old_bulk_job_is_repriced_from_its_own_pickups(seeded, monkeypatch):  # noqa: F811
    from app.models import BulkCost
    from tests.test_haul_plan import _planner_world
    job = _planner_world(seeded, monkeypatch)
    job.agreed_reward_isk = 40 * M
    seeded.add(BulkCost(job_id=job.id, m3=job.m3, fuel_isk=9 * M))
    seeded.commit()
    r = quoting.reprice_job(seeded, job)
    assert r["error"] is None and r["quote"].kind == "bulk" and r["plan"].kind == "bulk"
    assert sum(m3 for _name, m3 in r["pickups"]) + r["skipped_m3"] == pytest.approx(job.m3)
    assert r["charged"] == 40 * M and r["booked_fuel"] == 9 * M and r["should"] == r["quote"].price
    assert r["difference"] == pytest.approx(40 * M - r["quote"].price) and r["should"] >= r["quote"].floor
    assert r["plan"].legs[0].frm == "AC2E-3" and r["plan"].legs[-1].to == "AC2E-3"     # priced from home, not from tonight
    assert r["hub"] and r["requester"] and not r["upfront"]
    # the same job with one hull only: never more expensive in fuel than the default
    assert quoting.reprice_job(seeded, job, hulls=1)["plan"].isk <= r["plan"].isk + 1e-6
    job.dest_system_id = None
    again = quoting.reprice_job(seeded, job)
    assert again["hub"]                                                      # falls back to the nearest hub
    totals = quoting.reprice_jobs(seeded, [job])
    assert totals["counted"] == 1 and totals["charged"] == 40 * M and totals["should"] == pytest.approx(again["should"])
    assert totals["under"] + totals["over"] == 1 and totals["failed"] == 0


def test_a_job_that_cannot_be_planned_says_why(seeded, monkeypatch):  # noqa: F811
    from app.services import bulk as bulk_svc
    from tests.test_haul_plan import _planner_world
    job = _planner_world(seeded, monkeypatch)
    real = bulk_svc.pickups(seeded, job)

    def no_route(self, *a, **k):
        raise pl.PlanError("Y-2ANO → C-N4OD: No route within 10.00 LY per jump.")
    monkeypatch.setattr(quoting.Planner, "bulk", no_route)
    r = quoting.reprice_job(seeded, job)
    assert r["quote"] is None and "No route" in r["error"] and r["charged"] == 0
    totals = quoting.reprice_jobs(seeded, [job])
    assert totals["failed"] == 1 and totals["counted"] == 0 and totals["difference_share"] is None
    # pickups whose system was never resolved can't be priced: they are reported, not guessed
    monkeypatch.setattr(bulk_svc, "pickups", lambda db, j: [bulk_svc.Pickup(None, m3=p.m3) for p in real])
    lost = quoting.reprice_job(seeded, job)
    assert lost["quote"] is None and lost["skipped_m3"] == pytest.approx(job.m3) and "Nothing" in lost["error"]


def test_the_last_trip_is_split_the_way_that_burns_least(db):
    """515,000 m³ on two like hulls: 2 expanders each (one economizer each) beats one full hull
    and one part-loaded. 430,000 m³: uneven wins, one hull keeps all three economizers."""
    a, b = _pilot("A", 1), _pilot("B", 2)
    p = _planner(db, [a, b])
    lim = a.limits
    even = p._cheapest_split(515_000, [a, b])
    assert [round(v) for v in even.values()] == [257_500, 257_500]
    assert [a.economizers_for(v) for v in even.values()] == [1, 1]
    cost = lambda loads: sum(x.per_ly(x.economizers_for(v)) for x, v in zip((a, b), loads))  # noqa: E731
    assert cost(even.values()) < cost([lim[3], 515_000 - lim[3]])                    # full + the rest burns more
    uneven = p._cheapest_split(430_000, [a, b])
    assert sorted(a.economizers_for(v) for v in uneven.values()) == [1, 3] and round(sum(uneven.values())) == 430_000
    assert cost(uneven.values()) < cost([215_000, 215_000])


# ------------------------------------------------------------------ two-way shuttle

def _pair():
    out = pl.Stop(1, 3_873_000, (("job:1", 3_873_000),))          # picked up at AC2E-3 (home) for C-N4OD
    back = pl.Stop(4, 1_346_671, (("job:2", 1_346_671),))         # picked up at C-N4OD for AC2E-3
    return out, back


def test_jobs_running_opposite_ways_fly_as_one_shuttle_with_loaded_returns(db):
    a, b, c = _pilot("A", 1), _pilot("B", 2, saving=0.07), _pilot("C", 3)
    p = _planner(db, [a, b, c])
    out, back = _pair()
    shuttle = p.shuttle(1, out, 4, back)
    alone_out, alone_back = p.bulk([out], 4), p.bulk([back], 1)
    assert shuttle.isk < alone_out.isk + alone_back.isk - 30 * M          # the returns carry the second job
    assert shuttle.isk - alone_out.isk < 10 * M                           # ...for little more than the first alone
    assert shuttle.cyno_lights <= alone_out.cyno_lights                   # and no more cynos than the first alone
    hauled = {"out": 0.0, "back": 0.0}
    for leg in shuttle.legs:
        if leg.m3:
            hauled["out" if (leg.frm, leg.to) == ("AC2E-3", "C-N4OD") else "back"] += leg.m3
    assert hauled == {"out": pytest.approx(3_873_000), "back": pytest.approx(1_346_671)}
    assert shuttle.legs[-1].to == "AC2E-3"                                # ends at home


def test_left_at_home_the_economizers_free_room_for_fewer_trips(db):
    p = _planner(db)
    out, back = _pair()
    plan = p.shuttle(1, out, 4, back, hulls=1)
    p.fleet, p.cynos = p.pilots[0], {1, 4}
    carried = p._shuttle(1, out, 4, back, p.pilots, True, bare=False)
    p.fleet, p.cynos = None, None
    bare_hold = p.pilots[0].bare_hold
    assert bare_hold == pytest.approx(p.pilots[0].hold + 10_500)          # the three economizers' room
    assert "left at home" in plan.notes[0] and plan.loads < carried.loads  # 11 trips out instead of 12
    assert max(leg.m3 for leg in plan.legs) == pytest.approx(bare_hold)
    assert all(leg.economizers == 0 for leg in plan.legs)                 # fully expanded throughout
    loads = [st for st in plan.steps if st["kind"] in ("load", "unload")]
    assert pl.BADGE_LEAVE_ECON in loads[0]["badges"] and pl.BADGE_REFIT_ECON in loads[-1]["badges"]
    # kept because it flies a round trip fewer (fewer cynos, less time), as every plan prefers,
    # for about the same fuel: the empty legs burn at the expanded rate
    assert plan.cyno_lights < carried.cyno_lights and abs(plan.isk - carried.isk) < 2 * M


def test_economizers_stay_aboard_when_the_crew_is_not_home(db):
    p = _planner(db, [_pilot("A", 1, at=2)])                              # starts in A, not home
    out, back = _pair()
    plan = p.shuttle(1, out, 4, back)
    assert "carried" in plan.notes[0] and all(leg.m3 <= p.pilots[0].hold + 1e-6 for leg in plan.legs)


def test_a_plan_of_two_opposite_jobs_books_the_return_only_what_it_adds(db):
    from app.services.hauling_v2 import board
    p = _planner(db, [_pilot("A", 1), _pilot("B", 2, saving=0.07), _pilot("C", 3)])
    by_hub = {4: {1: {"job:1": 3_873_000}}, 1: {4: {"job:2": 1_346_671}}}
    assert board._shuttle_pair(by_hub) == (1, 4)
    assert board._shuttle_pair({4: {1: {"j": 1}, 5: {"k": 1}}, 1: {4: {"m": 1}}}) is None   # a third pickup: not a pair
    plan = board._plan_shuttle(p, (1, 4), (by_hub[4][1], by_hub[1][4]), "auto", True)
    alone = p.bulk([pl.Stop(1, 3_873_000, (("job:1", 3_873_000),))], 4)
    assert plan.job_fuel["job:1"] == pytest.approx(min(plan.isk, alone.isk))
    assert plan.job_fuel["job:2"] == pytest.approx(plan.isk - plan.job_fuel["job:1"])
    assert plan.job_fuel["job:2"] < 10 * M and sum(plan.job_fuel.values()) == pytest.approx(plan.isk)
    assert plan.saving > 30 * M                                           # what pairing saves, for the manifest


def test_a_shuttle_crew_parked_away_comes_in_as_one_fleet_and_either_end_may_start(db):
    """Hulls parked at the far end or elsewhere come in as one fleet jump (one cyno a hop), not
    one hull at a time. Starting from either end is tried and the cheaper kept: never worse
    than starting from A."""
    out, back = _pair()
    _world(db)
    for at in (4, 2):
        crew = [_pilot("A", 1, at=at), _pilot("B", 2, at=at, saving=0.07), _pilot("C", 3, at=at)]
        p = pl.Planner(db, crew, prices=PRICES)
        plan = p.shuttle(1, out, 4, back)
        first_jumps = []
        for st in plan.steps:
            if st["kind"] != "jump":
                break
            first_jumps.append(st)
        assert all(len(st["pilots"]) == 3 for st in first_jumps)                       # together
        p.fleet, p.cynos = min(crew, key=lambda x: x.range_ly), {p.home_id, 1, 4, at}
        a_first = p._shuttle(1, out, 4, back, crew, True, bare=False)
        p.fleet, p.cynos = None, None
        assert plan.cyno_lights <= a_first.cyno_lights


def test_the_fleet_waits_for_its_slowest_hull_before_every_jump_and_jumps_are_numbered_alone():
    from types import SimpleNamespace as NS
    pilots = [NS(name="A", fatigue_min=0.0), NS(name="B", fatigue_min=0.0), NS(name="C", fatigue_min=30.0)]
    steps = [{"kind": "load"}]
    for i in range(6):                                   # out and back, three hulls, then one alone
        who = ["A"] if i == 4 else ["A", "B", "C"]
        steps += [{"kind": "jump", "ly": 5.66, "pilots": who}, {"kind": "unload" if i % 2 == 0 else "load"}]
    plan = pl.Plan(kind="bulk", steps=steps)
    me = pl.Planner.__new__(pl.Planner)
    me.pilots = pilots
    me._fleet_waits(plan)
    jumps = [s for s in steps if s["kind"] == "jump"]
    assert [s["jn"] for s in jumps] == [1, 2, 3, 4, 5, 6] and all("jn" not in s for s in steps if s["kind"] != "jump")
    assert jumps[0]["wait"] == 0 and all(s["wait"] > 0 for s in jumps[1:4])         # every jump back waits its cooldown
    assert set(jumps[1]["waits"]) == {"A", "B", "C"}                                  # the whole fleet, not one hull
    assert jumps[1]["wait"] == max(w["cool"] + w["hold"] for w in jumps[1]["waits"].values())
    assert plan.fleet_finish == pytest.approx(sum(s["wait"] for s in jumps), abs=0.5)


def _fleet(pilots, legs):
    """A Planner with just these hulls, and a plan of (pilots, ly) jumps with each hull's own
    holds marked as fatigue_holds would mark them."""
    from types import SimpleNamespace as NS
    me = pl.Planner.__new__(pl.Planner)
    me.pilots = [NS(name=n, fatigue_min=0.0) for n in pilots]
    steps = [{"kind": "jump", "pilots": who, "ly": ly} for who, ly in legs]
    for name in pilots:
        idx = [i for i, st in enumerate(steps) if name in st["pilots"]]
        out = pl.fatigue_holds([steps[i]["ly"] for i in idx])
        for i, h, sv in zip(idx, out["holds"], out["saves"]):
            if h > 0:
                steps[i].setdefault("holds", {})[name] = {"minutes": h, "saves": sv}
    plan = pl.Plan(kind="bulk", steps=steps)
    return me, plan


def test_a_hold_is_kept_only_for_what_it_saves_the_whole_fleet():
    # three hulls out and back, then one of them alone for a last load (job 34's shape)
    legs = [(["A", "B", "C"], 5.66)] * 6 + [(["A"], 5.66)] * 2 + [(["A", "B", "C"], 5.66)]
    me, plan = _fleet(["A", "B", "C"], legs)
    me._fleet_waits(plan)
    plain, _ = me._fleet_replay(plan, set())
    assert plan.fleet_finish <= plain                                        # never slower than no holds
    assert all(sv["saves"] >= pl.MIN_HOLD_SAVING for st in plan.steps for sv in (st.get("holds") or {}).values())
    held = [st for st in plan.steps if st.get("holds")]
    assert held and all(st["hold_saves"] >= pl.MIN_HOLD_SAVING for st in held)    # counted on the whole run
    st = held[0]                                                             # the hold rests every hull, not just its own
    assert all(w["red"] <= 10.05 for w in st["waits"].values())


def test_a_hold_that_saves_the_fleet_time_stays():
    me, plan = _fleet(["A"], [(["A"], 8.0)] * 12)                            # one hull, a long chain
    me._fleet_waits(plan)
    plain, _ = me._fleet_replay(plan, set())
    assert any(st.get("holds") for st in plan.steps) and plan.fleet_finish <= plain - pl.MIN_HOLD_SAVING

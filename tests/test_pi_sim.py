"""The colony forecast: one planet played forward by hand-checkable numbers."""
from datetime import datetime, timedelta, timezone

from app.services import pi, pi_sim

SEEN = datetime(2026, 12, 1, tzinfo=timezone.utc)
AQ, ION, WATER, ELEC, COOL = 100, 101, 200, 201, 300
SCH = {1: {"cycle": 1800, "out": WATER, "qty": 20, "in": {AQ: 3000}}, 2: {"cycle": 1800, "out": ELEC, "qty": 20, "in": {ION: 3000}},
       3: {"cycle": 3600, "out": COOL, "qty": 5, "in": {WATER: 40, ELEC: 40}}}
KINDS = {10: ("launchpad", 10_000.0), 11: ("storage", 12_000.0)}
VOL = {AQ: .005, ION: .005, WATER: .19, ELEC: .19, COOL: .75}


def planet(aq=0, ion=0, cool=0, n1=2, n2=2, n3=2):
    """Store 1 holds the raw and the P1, pad 2 takes the Coolant."""
    pins = [{"pin_id": 1, "type_id": 11, "contents": [{"type_id": AQ, "amount": aq}, {"type_id": ION, "amount": ion}]},
            {"pin_id": 2, "type_id": 10, "contents": [{"type_id": COOL, "amount": cool}]}]
    routes, pid = [], 10
    for s, n in ((1, n1), (2, n2), (3, n3)):
        for _ in range(n):
            pins.append({"pin_id": pid, "type_id": 5, "schematic_id": s})
            routes += [[1, pid, t, q] for t, q in SCH[s]["in"].items()] + [[pid, 2 if s == 3 else 1, SCH[s]["out"], SCH[s]["qty"]]]
            pid += 1
    return pins, routes


def pulling(pins, routes, raw, pid, base=7000, hours=72, cycle=3600):
    pins.append({"pin_id": pid, "type_id": 12, "product_type_id": raw})
    routes.append([pid, 1, raw, 1])
    n = hours * 3600 // cycle
    return {pid: {"start": SEEN, "cycle": cycle, "units": pi.program(base, cycle, n)}}


def test_a_planet_on_stock_alone_makes_exactly_what_the_stock_gives():
    pins, routes = planet(aq=120_000, ion=1_200_000)
    f = pi_sim.play(pins, routes, SCH, KINDS, VOL, {}, SEEN)
    assert f["made"][COOL][-1] == 120_000 / 3000 * 20 / 40 * 5 == 100              # 40 cycles of Water, 800 units, 100 Coolant
    assert 9 <= f["short"][AQ] <= 11 and ION not in {t for t, h in f["short"].items() if h < 11}
    assert 9 <= f["stop"] <= 13 and f["full"] is None and f["need"][AQ] == 12_000
    assert f["stock"][ION][-1] == 0 or f["stock"][ION][-1] < 1_200_000             # the Electrolytes go on being made


def test_a_fed_planet_makes_ten_an_hour_and_lives_on_after_its_program():
    pins, routes = planet(aq=50_000, ion=50_000)
    pr = {**pulling(pins, routes, AQ, 90), **pulling(pins, routes, ION, 91)}
    f = pi_sim.play(pins, routes, SCH, KINDS, VOL, pr, SEEN)
    assert 700 <= f["made"][COOL][72] <= 720                                       # 10 an hour, less the first hour or so
    assert f["stop"] > 80 and f["brought"] == {}                                    # what piled up keeps it going past hour 72


def test_goods_that_do_not_fit_are_lost_and_said_so():
    pins, routes = planet(cool=13_300)                                             # a pad of 10,000 m3 with room for 33 Coolant
    pins[0]["contents"] = [{"type_id": AQ, "amount": 600_000}, {"type_id": ION, "amount": 600_000}]
    f = pi_sim.play(pins, routes, SCH, KINDS, VOL, {}, SEEN)
    assert f["made"][COOL][-1] == 33 and 3 <= f["full"] <= 6 and f["fill"][2][-1] == 100 and f["stop"] <= 6


def test_a_factory_planet_runs_until_what_you_brought_is_gone():
    pins, routes = planet(n1=0, n2=0, n3=6)
    pins[0]["contents"] = [{"type_id": WATER, "amount": 2400}, {"type_id": ELEC, "amount": 2400}]
    f = pi_sim.play(pins, routes, SCH, KINDS, VOL, {}, SEEN)
    assert f["made"][COOL][-1] == 300 and 9 <= f["stop"] <= 10                     # 6 factories, 240 an hour of each: ten hours
    assert f["brought"] == {WATER: 240, ELEC: 240}


def test_a_running_factory_finishes_its_cycle_and_unknown_recipes_are_not_guessed():
    pins, routes = planet()
    pins[-1]["_began"] = -1800
    f = pi_sim.play(pins, routes, SCH, KINDS, VOL, {}, SEEN)
    assert f["made"][COOL][0] == 0 and f["made"][COOL][1] == 5 == f["made"][COOL][-1]
    assert pi_sim.play(pins, routes, {k: v for k, v in SCH.items() if k != 3}, KINDS, VOL, {}, SEEN) is None
    assert pi_sim.play(pins, [], SCH, KINDS, VOL, {}, SEEN) is None


def test_a_planet_starting_from_nothing_has_not_stopped():
    """Emptied and restarted on a slow program: the first goods take hours. That is no stop."""
    pins, routes = planet()
    pr = {**pulling(pins, routes, AQ, 90, base=12000, hours=168, cycle=7200), **pulling(pins, routes, ION, 91, base=12000, hours=168, cycle=7200)}
    f = pi_sim.play(pins, routes, SCH, KINDS, VOL, pr, SEEN)
    assert f["stop"] > 160 and all(h > 100 for h in f["short"].values())


def test_playing_two_weeks_is_quick():
    import time
    pins, routes = planet(aq=1_000_000, ion=1_000_000)
    pr = {**pulling(pins, routes, AQ, 90, hours=336), **pulling(pins, routes, ION, 91, hours=336)}
    t = time.perf_counter()
    pi_sim.play(pins, routes, SCH, KINDS, VOL, pr, SEEN + timedelta(0))
    took = time.perf_counter() - t
    print("two weeks:", round(took * 1000), "ms")
    assert took < 1.0

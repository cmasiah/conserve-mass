"""Haul planner (hauls phase 3): trips sized to the cargo, chaining only when it saves
jumps, JFs starting where they are, the leg home, your tweaks."""
import pytest

from tests.test_bulk_plan import nomad
from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)

LY = 9_460_730_472_580_800


def _world(db):
    """A line of null-sec systems 4 LY apart: AC2E-3 (home) . A . B . C-N4OD . D, plus a
    high-sec system H beside A (no jumping in)."""
    from app.models import MapSystem
    for sid, name, x, sec in ((1, "AC2E-3", 0, -0.3), (2, "A", 4, -0.2), (3, "B", 8, -0.2),
                              (4, "C-N4OD", 12, -0.4), (5, "D", 16, -0.1), (6, "E", 20, -0.1),
                              (7, "H", 4.5, 0.7)):
        db.add(MapSystem(system_id=sid, name=name, constellation_id=1, region_id=1,
                         region_name="Fountain", security=sec, x=x * LY, y=0.0, z=0.0))
    db.commit()
    from app.services import jump
    jump._GRAPHS.clear()


def _stop(key, sid, name, m3, jobs=(1,)):
    from app.services.haul_plan import Stop
    return Stop(key, sid, name, f"{name} - Fortizar", -0.2, None, "Fortizar", m3=m3,
                contracts=[key], jobs=set(jobs))


def _plan(db, stops, pilots, **kw):
    from app.services.haul_plan import Options, plan
    return plan(db, Options(stops=stops, dest_id=4, pilots=pilots, **kw))


def _route(trip):
    return [s["to"] for s in trip["steps"] if s["kind"] == "jump"]


def test_small_pickup_sends_one_jf_and_a_big_one_the_fleet(db):
    _world(db)
    fleet = [nomad("A", 1), nomad("B", 2), nomad("C", 3)]
    out = _plan(db, [_stop(10, 3, "B", 200_000), _stop(11, 5, "D", 900_000)], fleet,
                start={1: 4, 2: 4, 3: 4})
    by_pick = {t["stops"][0]["system"]: t for t in out["trips"]}
    assert [j["pilot"] for j in by_pick["B"]["jfs"]] == ["A"]          # one JF carries 200k
    assert len(by_pick["D"]["jfs"]) == 3 and by_pick["D"]["m3"] == 900_000
    assert all(t["steps"][-1]["kind"] == "unload" for t in out["trips"])
    assert out["totals"]["m3"] == 1_100_000 and out["totals"]["trips"] == 2


def test_a_pickup_bigger_than_the_fleet_takes_several_trips(db):
    _world(db)
    out = _plan(db, [_stop(10, 5, "D", 1_500_000)], [nomad("A", 1), nomad("B", 2)], start={1: 4, 2: 4})
    assert [t["m3"] for t in out["trips"]] == pytest.approx([687_407, 687_407, 125_185], abs=2)
    assert len(out["trips"][-1]["jfs"]) == 1


def test_chaining_only_when_it_saves_jumps(db):
    _world(db)
    fleet = [nomad("A", 1), nomad("B", 2), nomad("C", 3)]
    # A and B lie on one line from C-N4OD: one trip picks up both (C-N -> A -> B -> C-N).
    out = _plan(db, [_stop(10, 2, "A", 100_000), _stop(11, 3, "B", 100_000)], fleet, start={1: 4, 2: 4, 3: 4})
    assert len(out["trips"]) == 1 and [s["system"] for s in out["trips"][0]["stops"]] in (["B", "A"], ["A", "B"])
    # E and B are on opposite sides (E->B is two jumps): chaining saves nothing, two trips.
    out = _plan(db, [_stop(10, 6, "E", 100_000), _stop(11, 3, "B", 100_000)], fleet, start={1: 4, 2: 4, 3: 4})
    assert len(out["trips"]) == 2


def test_jfs_start_where_they_are_and_the_leg_home_is_its_own_trip(db):
    _world(db)
    out = _plan(db, [_stop(10, 3, "B", 300_000)], [nomad("A", 1)], start={1: 1}, end_id=1)
    first = out["trips"][0]
    assert _route(first)[0] in ("A", "B") and _route(first)[-1] == "C-N4OD"   # from home
    home = out["trips"][-1]
    assert home["kind"] == "home" and _route(home)[-1] == "AC2E-3"
    assert out["cynos"][0]["system"] in ("A", "B")


def test_your_tweaks_jfs_per_pickup_order_and_midpoint(db):
    _world(db)
    fleet = [nomad("A", 1), nomad("B", 2)]
    out = _plan(db, [_stop(10, 3, "B", 100_000), _stop(11, 5, "D", 100_000)], fleet,
                start={1: 4, 2: 4}, jfs_at={11: 2}, order=[11, 10], via={10: 2})
    first, second = out["trips"]
    assert first["stops"][0]["system"] == "D" and len(first["jfs"]) == 2       # your order, 2 JFs
    assert "A" in _route(second)                                               # via your midpoint


def test_steps_are_concise_with_waits_and_economizer_badges(db):
    _world(db)
    out = _plan(db, [_stop(10, 5, "D", 50_000)], [nomad("A", 1)], start={1: 1})
    steps = out["trips"][0]["steps"]
    load = next(s for s in steps if s["kind"] == "load")
    assert load["econ"] == ["A"]                         # 50k fits the bare hull: economizers
    jumps = [s for s in steps if s["kind"] == "jump"]
    assert all({"to", "wait", "ly", "fuel"} <= set(s) for s in jumps)
    assert any(s["wait"] > 0 for s in jumps[1:])         # fatigue makes later jumps wait


def test_unreachable_pickup_is_reported(db):
    _world(db)
    out = _plan(db, [_stop(10, 7, "H", 10_000)], [nomad("A", 1)], start={1: 4})
    # High-sec: landed next door and gated in, or reported; never jumped into.
    assert out["unreachable"] == ["H"] or any(s["kind"] == "gates" for t in out["trips"] for s in t["steps"])


def test_planner_page_plans_tweaks_and_trip_done(client, seeded, monkeypatch):
    import re
    from app.models import BulkJob
    from app.services import jump as jsvc
    from tests.test_hauls import _job_with_goods
    job, _items = _job_with_goods(seeded, monkeypatch)
    jsvc._GRAPHS.clear()

    async def no_net(*a, **k):
        return None
    monkeypatch.setattr(jsvc, "ensure_incursions", no_net)
    monkeypatch.setattr(jsvc, "profiles", lambda db, enabled_only=False: [nomad("Hauler A", 1)])
    page = client.get(f"/hauls/plan?job={job.id}").text
    assert "Haul planner" in page and "LJ-TZW" in page and "Y-2ANO" in page
    assert "Trip 1" in page and "What to charge" in page and "jmap-data" in page
    assert "Unload at <strong>C-N4OD</strong>" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    # Leave Y-2ANO for another night; send 1 JF to LJ-TZW via Y-2ANO (it starts at AC2E-3).
    client.post("/hauls/plan", data={"csrf": csrf, "stops_form": "1", "stop": ["5001"],
                                     "jfs_5001": "1", "via_5001": "Y-2ANO"})
    page = client.get("/hauls/plan").text
    assert page.count("trip-card") == 1 and "Jump to <strong>Y-2ANO</strong>" in page
    # Fly it: the pickup is cleared on the job and drops out of the next plan.
    client.post("/hauls/plan/done", data={"csrf": csrf, "stop": ["5001:50000"]})
    seeded.expire_all()
    assert 5001 in {p.location_id for p in seeded.get(BulkJob, job.id).pickups_done}
    page = client.get("/hauls/plan").text
    assert "Trip 1" not in page
    client.post("/hauls/plan/reset", data={"csrf": csrf})
    assert "Y-2ANO" in client.get("/hauls/plan").text
    from app.services.bulk_plan import pricing_settings
    client.post("/hauls/plan/pricing", data={"csrf": csrf, "isk_per_jump": "5m", "risk_pct": "1"})
    seeded.expire_all()
    assert pricing_settings(seeded) == {"isk_per_jump": 5e6, "risk_pct": 1.0}


def test_first_trip_is_the_one_nearest_to_where_the_fleet_is(db):
    _world(db)
    stops = lambda: [_stop(10, 5, "D", 300_000), _stop(11, 1, "AC2E-3", 300_000)]
    # At home: the pickup at home goes first (no jumps), then D.
    out = _plan(db, stops(), [nomad("A", 1)], start={1: 1})
    assert [t["stops"][0]["system"] for t in out["trips"]] == ["AC2E-3", "D"]
    # Already at C-N4OD: nearest to the destination first (D is one jump, home two).
    out = _plan(db, stops(), [nomad("A", 1)], start={1: 4})
    assert out["trips"][0]["stops"][0]["system"] == "D"

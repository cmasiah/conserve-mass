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


def test_only_as_many_ticked_jfs_fly_as_the_load_needs_unless_you_set_the_count(db):
    _world(db)
    fleet = [nomad("A", 1), nomad("B", 2), nomad("C", 3)]
    out = _plan(db, [_stop(10, 3, "B", 200_000), _stop(11, 5, "D", 900_000)], fleet,
                start={1: 4, 2: 4, 3: 4})
    by_pick = {t["stops"][0]["system"]: t for t in out["trips"]}
    assert [j["m3"] for j in by_pick["B"]["jfs"]] == [200_000]            # one hold's worth: one JF
    assert len(by_pick["D"]["jfs"]) == 3 and by_pick["D"]["m3"] == 900_000  # 900k needs all three
    assert [j["m3"] for j in by_pick["D"]["jfs"]] == pytest.approx([300_000] * 3, abs=2)
    one = _plan(db, [_stop(10, 3, "B", 200_000)], fleet, start={1: 4, 2: 4, 3: 4}, jfs_at={10: 1})
    assert [j["pilot"] for j in one["trips"][0]["jfs"]] == ["A"]
    two = _plan(db, [_stop(10, 3, "B", 200_000)], fleet, start={1: 4, 2: 4, 3: 4}, jfs_at={10: 2})
    assert [j["m3"] for j in two["trips"][0]["jfs"]] == pytest.approx([100_000] * 2, abs=2)   # you asked for two
    assert all(t["steps"][-1]["kind"] == "unload" for t in out["trips"])
    assert out["totals"]["m3"] == 1_100_000 and out["totals"]["trips"] == 2


def test_a_pickup_bigger_than_the_fleet_takes_several_trips(db):
    _world(db)
    out = _plan(db, [_stop(10, 5, "D", 1_500_000)], [nomad("A", 1), nomad("B", 2)], start={1: 4, 2: 4})
    assert [t["m3"] for t in out["trips"]] == pytest.approx([687_407, 687_407, 125_185], abs=2)
    assert [len(t["jfs"]) for t in out["trips"]] == [2, 2, 1]               # the leftover 125k needs one JF


def test_a_leftover_drop_off_choice_is_shown_cleared_by_open_route_and_by_one_click(client, seeded, monkeypatch):
    import re
    from sqlalchemy import select
    from app.models import Contract, MapSystem
    from app.services.haul_plan import STATE_KEY
    from app.services.jump import _get_json, _set_json
    job = _planner_world(seeded, monkeypatch)
    seeded.add(MapSystem(system_id=77, name="R3W-XU", constellation_id=1, region_id=1,
                         region_name="Fountain", security=-0.4, x=0.0, y=0.0, z=0.0))
    for c in seeded.scalars(select(Contract).where(Contract.job_id == job.id)):
        c.title, c.drop_system_id = "Bulk to R3W https://janice.example/a/c-n4od-ac2", None
    seeded.commit()
    _set_json(seeded, STATE_KEY, {"jobs": [job.id], "dest": 1, "dest_job": job.id})
    seeded.commit()
    page = client.get("/hauls/plan").text                                 # the planner on its own: override stands
    assert "because you picked it here" in page and "as the job says (R3W-XU)" in page
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post("/hauls/plan", data={"csrf": token, "jobs_form": "1", "route_form": "1", "job": str(job.id),
                                     "dest": "1", "reset_dest": "1", "start": "home", "end": "home"})
    seeded.expire_all()
    assert not (_get_json(seeded, STATE_KEY, {}) or {}).get("dest")
    _set_json(seeded, STATE_KEY, {"jobs": [job.id], "dest": 1, "dest_job": job.id})
    seeded.commit()
    after = client.get(f"/hauls/plan?job={job.id}").text                    # Open route from the job page
    assert "because you picked it here" not in after and "→ R3W-XU" in after


def test_pilot_cards_and_ticking_a_pilot_makes_them_available_not_busy(client, seeded, monkeypatch):
    import re
    from app.services import jump as jsvc
    job = _planner_world(seeded, monkeypatch)
    pilots = [nomad("Hauler A", 1), nomad("Hauler B", 2), nomad("Hauler C", 3)]

    async def no_net(*a, **k):
        return None
    monkeypatch.setattr(jsvc, "ensure_incursions", no_net)
    monkeypatch.setattr(jsvc, "profiles", lambda db, enabled_only=False: pilots)
    page = client.get(f"/hauls/plan?job={job.id}").text
    assert page.count('class="jfc on"') == 3 and "jfc-check" in page and "/portrait?size=64" in page
    form = re.search(r'<form[^>]*id="setup".*?</form>', page, re.S).group(0)
    token = re.search(r'name="csrf" value="([^"]+)"', form).group(1)

    def post(ids):
        client.post("/hauls/plan", data={"csrf": token, "jobs_form": "1", "route_form": "1", "job": str(job.id),
                                         "dest": "", "start": "home", "end": "home", "pilot": [str(i) for i in ids]})
        return client.get("/hauls/plan").text
    two = post([1, 2])
    assert two.count('class="jfc on"') == 2 and "Hauler C" in two
    three = post([1, 2, 3])
    assert three.count('class="jfc on"') == 3
    assert "1 JF (Hauler A)" in three                                       # a 30k job: one JF, whoever is ticked
    one = post([1])
    assert one.count('class="jfc on"') == 1 and "1 JF (Hauler A)" in one


def test_equal_trips_can_be_cheaper_and_every_jump_names_its_fit(db):
    from app.services.haul_plan import timeline
    _world(db)
    one = [nomad("A", 1)]
    fill = _plan(db, [_stop(11, 5, "D", 500_000)], one, start={1: 4})
    even = _plan(db, [_stop(11, 5, "D", 500_000)], one, start={1: 4}, even=True)
    f = [t["m3"] for t in fill["trips"] if t["kind"] == "haul"]
    e = [t["m3"] for t in even["trips"] if t["kind"] == "haul"]
    assert len(f) == len(e) == 2 and f[0] > f[1] and e[0] == pytest.approx(e[1], abs=2)
    fuel = lambda d: sum(d["totals"]["fuel_by_type"].values())
    assert fuel(even) != fuel(fill)                      # which is cheaper depends on the fits: the planner compares
    cards = timeline(fill)
    jumps = [c for c in cards if c["kind"] == "jump"]
    assert all(c["fit"] for c in jumps)
    assert any(not c["loaded"] and "economizers" in c["fit"] for c in jumps)     # empty out: economizers
    assert any(c.get("refit") for c in cards if c.get("load"))                  # the load names the refit


def test_split_choice_is_saved_and_the_planner_still_renders(client, seeded, monkeypatch):
    import re
    from app.services.haul_plan import STATE_KEY
    from app.services.jump import _get_json
    job = _planner_world(seeded, monkeypatch)
    page = client.get(f"/hauls/plan?job={job.id}").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post("/hauls/plan/split", data={"csrf": token, "even": "1"})
    seeded.expire_all()
    assert (_get_json(seeded, STATE_KEY, {}) or {}).get("even") is True
    page = client.get("/hauls/plan").text
    assert "Trip 1" in page
    assert 'id="quote"' in page and "Cost floor" in page and "Use this quote" in page   # price rules on the plan


def test_pilots_jumping_the_same_hop_are_one_step_with_their_fuel(db):
    from app.services.haul_plan import timeline
    _world(db)
    fleet = [nomad("A", 1), nomad("B", 2)]
    out = _plan(db, [_stop(10, 3, "B", 600_000)], fleet, start={1: 1, 2: 1})   # 600k needs both JFs
    jumps = [s for s in out["trips"][0]["steps"] if s["kind"] == "jump"]
    cards = timeline(out)
    first = cards[0]
    assert first["kind"] == "jump" and first["kicker"].startswith("Trip 1 start") and "load" in first["kicker"]
    assert sorted(first["pilots"]) == ["A", "B"] and first["all"] and first["trip"] == 1
    assert len([c for c in cards if c["kind"] == "jump"]) < len(jumps)       # fewer cards than raw jumps
    assert first["fuel"] and sum(first["fuel"].values()) > 0 and first["m3"] == 600_000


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
    assert "<dt>Unload</dt>" in page and "<strong>C-N4OD</strong>" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    # Leave Y-2ANO for another night; send 1 JF to LJ-TZW via Y-2ANO (it starts at AC2E-3).
    client.post("/hauls/plan", data={"csrf": csrf, "stops_form": "1", "stop": ["5001"], "shown": ["5001", "5002"],
                                     "jfs_5001": "1", "via_5001": "Y-2ANO"})
    page = client.get("/hauls/plan").text
    assert page.count("trip-card") == 2 and "<dt>Jump</dt>" in page and "<dt>Fuel</dt>" in page      # the trip, then the way home (the default)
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


# ------------------------------------------------------------------ cyno-jammed systems

def test_never_lands_in_a_jammed_system_and_gates_in_instead(db):
    from app.services import jump as jsvc
    _world(db)
    jsvc.set_jammed(db, 3, "jammer")           # B is cyno-jammed
    db.commit()
    out = _plan(db, [_stop(10, 3, "B", 100_000)], [nomad("A", 1)], start={1: 4})
    steps = out["trips"][0]["steps"]
    assert "B" not in [s["to"] for s in steps if s["kind"] == "jump"]
    assert any(s["kind"] == "gates" and s["to"] == "B" for s in steps)


# ------------------------------------------------------------------ phase 4: pricing

def _priced(monkeypatch):
    from app.services import prices
    monkeypatch.setattr(prices, "jita_buy", lambda db, ids: {16274: 1000.0})


def _setup_job(client, seeded, monkeypatch):
    import re
    from app.services import bulk_plan
    from app.services import jump as jsvc
    from tests.test_hauls import _job_with_goods
    job, _ = _job_with_goods(seeded, monkeypatch)
    jsvc._GRAPHS.clear()

    async def no_net(*a, **k):
        return None
    monkeypatch.setattr(jsvc, "ensure_incursions", no_net)
    monkeypatch.setattr(jsvc, "profiles", lambda db, enabled_only=False: [nomad("Hauler A", 1)])
    _priced(monkeypatch)
    bulk_plan.save_pricing(seeded, 5e6, 1.0)
    from app.models import Contract
    for cid in (1, 2):
        seeded.get(Contract, cid).value_isk = 1e9
    seeded.commit()
    page = client.get(f"/hauls/plan?job={job.id}").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    return job, page, csrf


def test_trip_done_books_its_cost_on_the_job_and_the_quote_covers_the_rest(client, seeded, monkeypatch):
    import re
    from app.models import BulkJob
    from app.services import haul_pricing
    job, page, csrf = _setup_job(client, seeded, monkeypatch)
    # The first trip's form, as the page posts it.
    form = re.search(r'<form method="post" action="/hauls/plan/done".*?</form>', page, re.S).group(0)
    data = {"csrf": csrf}
    stops = []
    for name, value in re.findall(r'name="([^"]+)" value="([^"]+)"', form):
        if name == "stop":
            stops.append(value)
        elif name != "csrf":
            data[name] = value
    data["stop"] = stops
    client.post("/hauls/plan/done", data=data)
    seeded.expire_all()
    job = seeded.get(BulkJob, job.id)
    row = job.costs[0]
    assert row.kind == "trip" and row.m3 == 50_000 and row.jumps > 0
    assert row.time_isk == 5e6 * row.jumps and row.risk_isk == 0.01 * 1e9 and row.fuel_isk > 0
    q = haul_pricing.quote(seeded, job)
    assert q["spent"]["total"] == row.total and q["rest"] and q["rest"]["m3"] == 50_000
    assert q["cost"] == q["spent"]["total"] + q["rest"]["total"]
    jp = client.get(f"/contracts/bulk/{job.id}").text
    assert "Cost &amp; quote" in jp and "Spent so far" in jp and "Still to haul" in jp and "+25%" in jp
    # Take +25% as the agreed price; a booked trip can be removed.
    use = round(q["ladder"][1]["charge"])
    client.post(f"/hauls/{job.id}/quote", data={"csrf": csrf, "use": str(use)})
    client.post(f"/hauls/{job.id}/costs/{row.id}/delete", data={"csrf": csrf})
    seeded.expire_all()
    job = seeded.get(BulkJob, job.id)
    assert job.agreed_reward_isk == use and job.price_type == "quote" and job.costs == []


def test_a_trip_for_two_jobs_splits_its_cost_and_the_leg_home_by_size(seeded, monkeypatch):
    from app.models import BulkJob
    from app.services import haul_pricing
    from tests.test_hauls import _job_with_goods
    job, _ = _job_with_goods(seeded, monkeypatch)
    _priced(monkeypatch)
    from app.services import bulk_plan
    bulk_plan.save_pricing(seeded, 1e6, 0)
    # Move contract 2 (Y-2ANO) into its own job: two jobs, one trip loading both pickups.
    from app.models import Contract
    from app.services import hauls
    other = hauls.move_contract(seeded, seeded.get(Contract, 2), None)
    seeded.commit()
    rows = haul_pricing.record_trip(seeded, "trip", {"16274": 10_000}, 4,
                                    [(5001, 50_000), (5002, 50_000)], [job.id, other.id])
    by = {r.job_id: r for r in rows}
    assert by[job.id].m3 == by[other.id].m3 == 50_000
    assert by[job.id].fuel_isk == by[other.id].fuel_isk == 5e6 and by[job.id].time_isk == 2e6
    home = haul_pricing.record_trip(seeded, "home", {"16274": 2_000}, 2, [], [job.id, other.id])
    assert sum(r.fuel_isk for r in home) == 2e6 and all(r.m3 == 0 for r in home)
    seeded.commit()
    assert haul_pricing.spent(seeded.get(BulkJob, job.id))["total"] == by[job.id].total + home[0].total


def test_paid_upfront_job_shows_profit(client, seeded, monkeypatch):
    from app.models import BulkJob, Contract
    job, _page, _csrf = _setup_job(client, seeded, monkeypatch)
    for cid in (1, 2):
        seeded.get(Contract, cid).reward_isk = 300e6
    seeded.commit()
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Paid upfront" in page and "Profit" in page and "/quote" not in page
    assert seeded.get(BulkJob, job.id).upfront_isk == 600e6


def _incursion(db, *system_ids):
    from app.db import utcnow
    from app.services import jump as jsvc
    jsvc._set_json(db, jsvc.INCURSIONS_KEY, {"systems": {str(s): "established" for s in system_ids},
                                             "at": utcnow().isoformat()})
    db.commit()
    jsvc._GRAPHS.clear()


def test_incursion_pickup_waits_and_is_not_gated_into(db):
    _world(db)
    _incursion(db, 3)                           # B has an incursion
    out = _plan(db, [_stop(10, 3, "B", 100_000), _stop(11, 5, "D", 100_000)], [nomad("A", 1)], start={1: 4})
    assert out["incursion"] == ["B"]
    assert [t["stops"][0]["system"] for t in out["trips"]] == ["D"]
    assert not any(s["kind"] == "gates" for t in out["trips"] for s in t["steps"])


def test_incursion_at_the_destination_stops_the_plan(db):
    _world(db)
    _incursion(db, 4)                           # C-N4OD, the destination
    out = _plan(db, [_stop(10, 5, "D", 100_000)], [nomad("A", 1)], start={1: 1})
    assert out["trips"] == [] and out["dest_incursion"] == "C-N4OD"
    assert "active incursion" in out["warnings"][0]


def test_incursion_badges_on_the_job_page_and_hauls_list(client, seeded, monkeypatch):
    from tests.test_hauls import _job_with_goods
    job, _ = _job_with_goods(seeded, monkeypatch)
    _incursion(seeded, 11)                      # LJ-TZW, one of the pickups
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "pill small incursion" in page and "Active incursion at pickup LJ-TZW" in page
    assert "hv-pill hv-pill-incursion" in client.get("/contracts?kind=bulk").text
    _incursion(seeded, 2)                       # now the destination, C-N4OD
    assert "can't be delivered until it's gone" in client.get(f"/contracts/bulk/{job.id}").text


def test_cynos_are_named_and_the_timeline_matches_the_map(db):
    from app.services import haul_plan as hp
    _world(db)
    # From home to E (20 LY) needs a midpoint; then E -> C-N4OD; then home.
    out = _plan(db, [_stop(10, 6, "E", 100_000), _stop(11, 3, "B", 400_000)],
                [nomad("A", 1), nomad("B", 2)], start={1: 1, 2: 1}, end_id=1)
    assert out["cynos"] and all(not c["system"].isdigit() for c in out["cynos"])
    tl = hp.timeline(out)
    assert [c["n"] for c in tl] == list(range(len(tl)))
    assert tl[0]["kicker"].startswith("Trip 1 start") and tl[0]["frm"] == "AC2E-3"     # no separate start card
    assert not any(c["kind"] == "start" for c in tl) or tl[0]["kind"] == "start"
    assert any(c["kicker"].endswith("jump & load") for c in tl) and any(c["kicker"].endswith("arrive & unload") for c in tl)
    assert any(c["kicker"].startswith("Home · refit") for c in tl)
    payload, steps = hp.map_payload(db, out)
    assert len(steps) == len(tl)
    for c, st in zip(tl, steps):
        if c["kind"] == "jump":
            assert st["kind"] == "jump"
            leg = payload["legs"][st["leg"]]
            a, b = leg["jumps"][st["index"]][:2]
            assert payload["nodes"][b]["n"] == c["system"]                # the right jump lights up
        else:
            assert st["stop"] is True


def test_contracts_not_accepted_yet_are_still_planned(client, seeded, monkeypatch):
    from app.services import haul_plan as hp
    from tests.test_hauls import _job_with_goods
    job, _items = _job_with_goods(seeded, monkeypatch)
    full = sum(s.m3 for s in hp.stops_for(seeded, [job.id]))
    assert full > 0
    for c in job.live:
        c.status = "outstanding"
    seeded.commit()
    stops = hp.stops_for(seeded, [job.id])
    assert sum(s.m3 for s in stops) == pytest.approx(full)         # same cargo, planned ahead
    assert sum(s.unaccepted for s in stops) == len(job.live) and all(s.unaccepted_m3 for s in stops)


def test_a_hub_named_in_a_contract_note_is_the_destination(seeded):
    from app.models import MapSystem
    from app.services import bulk
    hubs = [MapSystem(system_id=11, name="C-N4OD", constellation_id=1, region_id=1, region_name="F", security=-0.4, x=0, y=0, z=0),
            MapSystem(system_id=12, name="AC2E-3", constellation_id=1, region_id=1, region_name="F", security=-0.3, x=0, y=0, z=0)]
    assert bulk.hub_in_text("C-N please", hubs).name == "C-N4OD"
    assert bulk.hub_in_text("deliver to ac2 thanks", hubs).name == "AC2E-3"
    assert bulk.hub_in_text("c-n or AC2", hubs) is None            # two hubs: no guess
    assert bulk.hub_in_text("see you at the pub", hubs) is None


def _planner_world(seeded, monkeypatch):
    from app.services import jump as jsvc
    from tests.test_hauls import _job_with_goods
    job, _items = _job_with_goods(seeded, monkeypatch)
    jsvc._GRAPHS.clear()

    async def no_net(*a, **k):
        return None
    monkeypatch.setattr(jsvc, "ensure_incursions", no_net)
    monkeypatch.setattr(jsvc, "profiles", lambda db, enabled_only=False: [nomad("Hauler A", 1)])
    return job


def test_couriers_and_one_off_runs_plan_with_the_same_pricing_and_book_their_fuel(client, seeded, monkeypatch):
    import re
    from sqlalchemy import select as sel
    from app.models import BulkCost, MapSystem
    from app.services import haul_plan as hp, haul_pricing, revenue
    from app.db import utcnow
    from datetime import timedelta
    from tests.test_bulk import _store
    from tests.test_contract_sync import raw_contract
    job = _planner_world(seeded, monkeypatch)
    _store(seeded, [raw_contract(contract_id=900, status="in_progress", start_location_id=5002,
                                 end_location_id=5001, volume=30000.0, collateral=2e9)])
    seeded.commit()
    # A courier is a pickup like a bulk job's; with no job picked the plan is only the courier.
    stops = hp.stops_for(seeded, [], [900])
    assert [s.system for s in stops] == ["Y-2ANO"] and stops[0].couriers == {900} and stops[0].value == 2e9
    page = client.get("/hauls/plan").text
    assert 'name="courier" value="900"' in page and 'name="custom_from"' in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post("/hauls/plan", data={"csrf": csrf, "jobs_form": "1", "route_form": "1", "courier": "900", "dest": ""})
    page = client.get("/hauls/plan").text
    assert "What to charge" in page and "Courier " in page and "Trip 1" in page
    # Fly it: the courier comes out of the plan and its fuel is booked on the contract.
    client.post("/hauls/plan/done", data={"csrf": csrf, "stop": ["5002:30000"], "jumps": "4", "fuel_16273": "9000"})
    seeded.expire_all()
    row = seeded.scalars(sel(BulkCost)).one()
    assert row.contract_id == 900 and row.job_id is None and row.fuel_isk >= 0
    assert 'name="courier" value="900" checked' not in client.get("/hauls/plan").text
    # A one-off run from a typed system needs both ends, then plans like the rest.
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/hauls/plan").text).group(1)
    client.post("/hauls/plan", data={"csrf": csrf, "jobs_form": "1", "route_form": "1", "custom_from": "Y-2ANO", "custom_m3": "20000"})
    page = client.get("/hauls/plan").text
    assert "*Required" in page and 'class="req-f is-missing"' in page and "Trip 1" not in page
    client.post("/hauls/plan", data={"csrf": csrf, "jobs_form": "1", "route_form": "1", "custom_from": "Y-2ANO",
                                     "custom_to": "C-N4OD", "custom_m3": "20000", "dest": ""})
    page = client.get("/hauls/plan").text
    assert "One-off run" in page and "Trip 1" in page
    y = seeded.scalars(sel(MapSystem).where(MapSystem.name == "Y-2ANO")).one().system_id
    client.post("/hauls/plan/done", data={"csrf": csrf, "stop": [f"{y}:20000"], "jumps": "2", "fuel_16273": "5000"})
    seeded.expire_all()
    assert len(seeded.scalars(sel(BulkCost)).all()) == 2
    assert revenue.fuel_cost(seeded, utcnow() - timedelta(days=1)) >= 0


def test_route_calculator_hands_a_run_to_the_haul_planner(client, seeded, monkeypatch):
    _planner_world(seeded, monkeypatch)
    page = client.get("/hauls/plan?frm=Y-2ANO&to=C-N4OD").text
    assert 'name="custom_from" value="Y-2ANO"' in page and 'name="custom_to" value="C-N4OD"' in page
    assert "m³ to carry" in page and "is-missing" in page          # a load is still needed
    tabs = client.get("/jump?tab=cynos").text
    assert 'href="/hauls/plan"' in tabs and "Route calculator" in tabs and "Jammed systems" in tabs


def test_finished_couriers_get_an_estimated_cost_until_you_book_the_trip(client, seeded, monkeypatch):
    from sqlalchemy import select as sel
    from app.db import utcnow
    from app.models import BulkCost
    from app.services import haul_pricing
    from datetime import timedelta
    from tests.test_bulk import _iso, _store
    from tests.test_contract_sync import raw_contract
    _planner_world(seeded, monkeypatch)
    from app.models import MarketPrice
    now = utcnow()
    assert haul_pricing.auto_estimate_couriers(seeded) == 0          # no isotope price yet: nothing booked
    seeded.merge(MarketPrice(type_id=16274, jita_buy=500.0, jita_sell=520.0, source="fuzzwork", updated_at=now))
    _store(seeded, [raw_contract(contract_id=950, status="finished", start_location_id=5002, end_location_id=5001,
                                 volume=30000.0, collateral=2e9, date_accepted=_iso(now - timedelta(days=2)),
                                 date_completed=_iso(now - timedelta(days=1)))])
    seeded.commit()
    assert haul_pricing.auto_estimate_couriers(seeded) == 1
    seeded.commit()
    row = seeded.scalars(sel(BulkCost).where(BulkCost.contract_id == 950)).one()
    assert row.kind == "auto" and row.jumps > 0 and "estimate" in row.note
    assert haul_pricing.auto_estimate_couriers(seeded) == 0                 # once only
    # Booking the real trip replaces the estimate.
    haul_pricing.record_trip(seeded, "trip", {"16273": 9000}, 4, [(5002, 30000.0)], [], courier_ids=[950])
    seeded.commit()
    kinds = [r.kind for r in seeded.scalars(sel(BulkCost).where(BulkCost.contract_id == 950))]
    assert kinds == ["trip"]


def test_couriers_on_the_same_run_share_one_estimated_trip(client, seeded, monkeypatch):
    from sqlalchemy import select as sel
    from app.db import utcnow
    from app.models import BulkCost, MarketPrice
    from app.services import haul_pricing
    from datetime import timedelta
    from tests.test_bulk import _iso, _store
    from tests.test_contract_sync import raw_contract
    _planner_world(seeded, monkeypatch)
    now = utcnow()
    seeded.merge(MarketPrice(type_id=16274, jita_buy=500.0, jita_sell=520.0, source="fuzzwork", updated_at=now))
    done = lambda h: _iso(now - timedelta(hours=h))
    _store(seeded, [raw_contract(contract_id=960 + i, status="finished", start_location_id=5002, end_location_id=5001,
                                 volume=10000.0, collateral=1e9, date_accepted=done(30), date_completed=done(20 - i))
                    for i in range(3)])
    seeded.commit()
    assert haul_pricing.auto_estimate_couriers(seeded) == 3
    seeded.commit()
    rows = seeded.scalars(sel(BulkCost).where(BulkCost.contract_id.in_([960, 961, 962]))).all()
    assert len(rows) == 3 and all("one run for 3 couriers" in r.note for r in rows)
    assert len({round(r.fuel_isk, 2) for r in rows}) == 1 and rows[0].fuel_isk > 0     # one trip's fuel, split evenly


def test_contracts_with_different_drop_offs_are_read_from_titles_and_planned_as_a_chain(client, seeded, monkeypatch):
    import re
    from app.models import BulkJob, Contract
    from app.services import bulk
    job = _planner_world(seeded, monkeypatch)
    a, b = sorted(seeded.scalars(select_contracts := __import__("sqlalchemy").select(Contract).where(
        Contract.job_id == job.id)), key=lambda c: c.start_location_id)
    a.title, b.title = "to Y-2ANO please", "R3W stuff: to C-N"            # a is at LJ-TZW, b at Y-2ANO
    seeded.commit()
    n = bulk.read_drops(seeded, seeded.get(BulkJob, job.id))
    assert n >= 1
    seeded.commit()
    ids = {c.start_location_id: c.drop_system_id for c in (a, b)}
    assert len(set(ids.values())) == 2 and None not in ids.values()
    page = client.get(f"/hauls/plan?job={job.id}").text
    assert "as each contract says" in page
    assert page.count("trip-card") >= 2 and "→ Y-2ANO" in page and "→ C-N4OD" in page
    # Setting one by hand wins over the title, and a blank reads the titles again.
    csrf = re.search(r'name="csrf" value="([^"]+)"', client.get(f"/contracts/bulk/{job.id}").text).group(1)
    client.post(f"/hauls/{job.id}/drop", data={"csrf": csrf, "location_id": str(a.start_location_id), "system": "C-N4OD"})
    seeded.expire_all()
    assert seeded.get(Contract, a.contract_id).drop_manual and seeded.get(Contract, a.contract_id).drop_system_id == ids[b.start_location_id]
    client.post(f"/hauls/{job.id}/drop", data={"csrf": csrf, "location_id": str(a.start_location_id), "system": ""})
    seeded.expire_all()
    assert not seeded.get(Contract, a.contract_id).drop_manual and seeded.get(Contract, a.contract_id).drop_system_id == ids[a.start_location_id]
    assert "Ready to haul" in client.get("/hauling").text


def test_pickups_with_different_drop_offs_are_flown_as_one_tour(db):
    """Two pickups at home bound for B, a small one at C-N bound for B, and a big one at B
    bound for C-N: carry the home goods to B, take B's goods to C-N, load there for B, back
    for the rest of B's, then home. Not one round trip per drop-off."""
    from app.services.haul_plan import Options, plan_multi
    _world(db)
    fleet = [nomad("A", 1), nomad("B", 2), nomad("C", 3)]

    def s(key, sid, name, m3, drop):
        st = _stop(key, sid, name, m3)
        st.drop = drop
        return st
    stops = [s(1, 1, "AC2E-3", 120_000, 3), s(2, 1, "AC2E-3", 110_000, 3),
             s(3, 4, "C-N4OD", 60_000, 3), s(4, 3, "B", 1_500_000, 4)]
    out = plan_multi(db, Options(stops=stops, dest_id=4, end_id=1, pilots=fleet, start={1: 1, 2: 1, 3: 1}))
    haul = [t for t in out["trips"] if t["kind"] == "haul"]
    assert [(t["steps"][0]["at"] if t["steps"][0]["kind"] == "load" else None) for t in haul][:2] == ["AC2E-3", "B"]
    assert [t["dest"] for t in haul] == ["B", "C-N4OD", "B", "C-N4OD"]
    assert out["trips"][-1]["kind"] == "home" and out["trips"][-1]["steps"][-1]["to"] == "AC2E-3"
    assert out["totals"]["m3"] == 1_790_000
    assert sum(1 for t in haul for st in t["steps"] if st["kind"] == "load" and st["at"] == "AC2E-3") == 2


def test_opening_a_job_reads_drop_offs_from_titles_even_if_it_was_taken_in_without(client, seeded, monkeypatch):
    """A trusted corp's contracts go into a job from the inbox; opening the job (or the
    planner) reads "Bulk to X" from their titles so pickups go to their own drop-offs."""
    from sqlalchemy import select
    from app.models import Contract
    job = _planner_world(seeded, monkeypatch)
    a, b = sorted(seeded.scalars(select(Contract).where(Contract.job_id == job.id)), key=lambda c: c.start_location_id)
    a.title, b.title = "Bulk to Y-2ANO", "Bulk to C-N"
    a.drop_system_id = b.drop_system_id = None
    seeded.commit()
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "→ Y-2ANO" in page and "→ C-N4OD" in page
    assert page.count('class="pk ') == 2 and "pk-name" in page


def test_title_naming_a_system_that_is_not_a_hub_sets_the_drop_and_the_job_destination(client, seeded, monkeypatch):
    """"Bulk to R3W" for goods in C-N: R3W isn't one of the two hubs and has no contract
    there yet, but it is in the hubs' region, so it is the drop-off (and the job's)."""
    from sqlalchemy import select
    from app.models import Contract, MapSystem
    from app.services import bulk
    job = _planner_world(seeded, monkeypatch)
    seeded.add(MapSystem(system_id=77, name="R3W-XU", constellation_id=1, region_id=1,
                         region_name="Fountain", security=-0.4, x=0.0, y=0.0, z=0.0))
    cs = list(seeded.scalars(select(Contract).where(Contract.job_id == job.id)))
    for c in cs:
        c.title, c.drop_system_id = "Bulk to R3W https://janice.example/a/x", None
    job.dest_override = False
    seeded.commit()
    page = client.get(f"/contracts/bulk/{job.id}").text
    seeded.expire_all()
    assert seeded.get(type(job), job.id).dest_system_id == 77
    assert "→ R3W-XU" in page and '<option value="77" selected>R3W-XU</option>' in page


def test_changing_pilots_keeps_a_non_hub_drop_off(client, seeded, monkeypatch):
    """The Deliver to box used to list only the hubs, so a job going to R3W showed the first
    hub; saving the form (unticking a pilot) then swapped the drop-off for it."""
    import re
    from sqlalchemy import select
    from app.models import Contract, MapSystem
    job = _planner_world(seeded, monkeypatch)
    seeded.add(MapSystem(system_id=77, name="R3W-XU", constellation_id=1, region_id=1,
                         region_name="Fountain", security=-0.4, x=0.0, y=0.0, z=0.0))
    for c in seeded.scalars(select(Contract).where(Contract.job_id == job.id)):
        c.title, c.drop_system_id = "Bulk to R3W", None
    seeded.commit()
    page = client.get(f"/hauls/plan?job={job.id}").text
    assert "as the job says (R3W-XU)" in page and '<option value="77"' in page
    form = re.search(r'<form[^>]*id="setup".*?</form>', page, re.S).group(0)
    data = {"csrf": re.search(r'name="csrf" value="([^"]+)"', form).group(1), "jobs_form": "1", "route_form": "1",
            "job": str(job.id), "dest": "", "start": "home", "end": "home"}
    client.post("/hauls/plan", data=data)
    after = client.get("/hauls/plan").text
    assert 'value="" selected>as the job says (R3W-XU)' in after      # still no override
    assert "→ R3W-XU" in after


def test_bulky_pickups_get_a_per_jf_list_and_fine_grained_ones_do_not(db):
    from app.services.haul_plan import attach_manifests
    _world(db)
    fleet = [nomad("A", 1), nomad("B", 2)]
    bulky = _stop(1, 3, "B", 600_000)
    bulky.items = {11: [20, 10_000.0], 12: [20, 20_000.0], 14: [250, 5.0]}   # + 250 small ones: not listed
    fine = _stop(2, 5, "D", 150_000)
    fine.items = {13: [1_500_000, 0.1]}                           # a million small units
    out = _plan(db, [bulky, fine], fleet, start={1: 4, 2: 4})
    attach_manifests(db, out, [bulky, fine], fleet)
    by_pick = {t["stops"][0]["system"]: t for t in out["trips"] if t["kind"] == "haul"}
    rows = by_pick["B"]["manifest"]
    assert {r["pilot"] for r in rows} == {"A", "B"} and sum(r["m3"] for r in rows) in (600_000, 601_250)
    assert all(r["m3"] <= r["cap"] for r in rows) and all(r["lines"] for r in rows)
    assert sum(q for r in rows for _n, q, _m in r["lines"]) == 40      # the 250 small ones are not listed
    assert "manifest" not in by_pick["D"]


def test_job_page_header_stations_copy_and_sync(client, seeded, monkeypatch):
    import re
    job = _planner_world(seeded, monkeypatch)
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "stage-banner" in page and "Stations" in page and "Pickups</h3>" not in page
    assert 'class="job-name"' in page and "Copy items" in page and "sync-now" in page
    assert "Hover a pickup" not in page and "Done?" in page
    assert page.count('class="cv" data-copy=') >= 2            # contract m3 and value copy on click
    assert "<strong>Pilots</strong>" in page and "<strong>Fuel</strong>" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/system/sync-now", data={"csrf": csrf, "back": f"/contracts/bulk/{job.id}"}, follow_redirects=False)
    assert r.headers["location"] == f"/contracts/bulk/{job.id}"
    r = client.post("/system/sync-now", data={"csrf": csrf, "back": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/hauling"


def test_job_placards_and_the_value_flip(client, seeded, monkeypatch):
    job = _planner_world(seeded, monkeypatch)
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert page.count('class="kpis"') == 1 and 'id="valflip"' in page
    assert 'class="face front"' in page and 'class="face back"' in page
    assert "delivering to" in page and "chip-sys" in page and "contracts accepted" in page
    assert 'id="cost"' in page and 'class="card px"' in page          # hidden while flipped
    assert "body.sanitized" not in page                               # the rule lives in the stylesheet


def test_a_tour_flies_the_fewest_jfs_that_do_not_add_a_jump(db):
    from app.services.haul_plan import Options, plan_tour
    _world(db)
    fleet = [nomad("A", 1), nomad("B", 2), nomad("C", 3)]

    def tour(m3):
        a, d = _stop(10, 2, "A", m3), _stop(11, 5, "D", m3)
        a.drop, d.drop = 4, 3                                          # A -> C-N4OD and D -> B: two drop-offs
        return plan_tour(db, Options(stops=[a, d], dest_id=4, end_id=1, pilots=fleet,
                                     start={1: 1, 2: 1, 3: 1}))
    small = tour(100_000)
    assert {len(t["jfs"]) for t in small["trips"]} == {1}              # 200k in all: one JF is enough
    assert max(len(t["jfs"]) for t in tour(1_000_000)["trips"]) == 3   # a million at once needs all three

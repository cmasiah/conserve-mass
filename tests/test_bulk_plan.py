"""Bulk-job planning: the fleet tour (sorties, fits, fatigue, cynos)."""
import pytest

from app.services.bulk_plan import (Cargo, Hop, PickupCargo, best_split, cyno_plan, fits,
                                    fleet_moves, jump_fatigue, plan, steps)

# Systems on a line; one jump per 5 LY. base=0, dest=1, pickups 2..5.
POS = {0: 0, 1: 4, 2: 3, 3: 3.5, 4: 8, 5: 12}
NAMES = {0: "AC2E-3", 1: "C-N4OD", 2: "LBGI-2", 3: "WMH-SO", 4: "LJ-TZW", 5: "006-L3"}
HULL = 354_203.7 / 1.29 ** 3          # a Nomad: 3 ORE expanders = 354,203.7 m3


def route(a, b, prefer=None):
    d = abs(POS[a] - POS[b])
    if d == 0:
        return Hop(0, [], [])
    n = max(1, int(d // 5 + (d % 5 > 0)))
    mids = [f"mid{a}{b}{i}" for i in range(n - 1)]
    ids = [900 + 10 * a + b * 100 + i for i in range(n - 1)] + [b]
    return Hop(n, [d / n] * n, mids, ids, mids + [NAMES[b]], [-0.5] * n)


def nomad(name, cid=1):
    from app.services.jump import BONUS_DEFAULTS, Profile
    p = Profile(cid, name, ship_name="Nomad", hull_cargo=HULL, hull_fuel=1000, range_ly=10,
                fuel_per_ly=1000, ore=3, bonus=dict(BONUS_DEFAULTS))
    p.fuel_type = 16274
    return p


def pick(sid, *items):
    return PickupCargo(sid, NAMES[sid], 5000 + sid, NAMES[sid] + " - Athanor",
                       [Cargo(tid, n, q, u, 10.0) for tid, n, q, u in items])


def jumps_of(sortie, pilot=None):
    return [st for r in sortie["jfs"] if pilot in (None, r["pilot"])
            for st in r["steps"] if st["kind"] == "jump"]


def test_fits_match_the_game_and_the_cheapest_split():
    f = fits(nomad("A"))
    assert f[3].cap == pytest.approx(354_203.7 - 3 * 3500, abs=1)    # 343,703.7
    assert f[0].cap == pytest.approx(HULL) and f[0].label == "3 economizers"
    assert f[1].label == "1 ORE expander + 2 economizers"
    assert f[0].per_ly < f[1].per_ly < f[3].per_ly
    # 400k with two JFs: 1 ORE + 2 economizers each (418k) burns less than one full
    # (3 ORE) and one with economizers only.
    split = best_split([nomad("A"), nomad("B", 2)], 400_000)
    assert sorted(x.ore for x in split) == [1, 1]
    # 600k: one full and one with 2 ORE expanders.
    assert sorted(x.ore for x in best_split([nomad("A"), nomad("B", 2)], 600_000)) == [2, 3]


def test_jump_fatigue_follows_ccp_rules():
    cd, fat = jump_fatigue(0, 7.0)               # JF: 7 LY counts as 0.7
    assert (cd, fat) == (pytest.approx(1.7), pytest.approx(17.0))
    cd2, fat2 = jump_fatigue(fat - cd, 7.0)      # jump again as soon as the cooldown ends
    assert cd2 == pytest.approx(1.7) and fat2 == pytest.approx(max(17.0, (17 - 1.7) * 1.7))
    assert jump_fatigue(299, 10)[1] == 300 and jump_fatigue(1000, 10)[0] == 30


def test_tour_starts_at_home_chains_pickups_and_ends_at_home():
    pickups = [pick(2, (34, "Tritanium", 50_000_000, 0.01)),      # 500k m3
               pick(3, (35, "Pyerite", 2_000_000, 0.01)),          # 20k
               pick(4, (36, "Mexallon", 3_000_000, 0.01))]         # 30k
    out = plan(pickups, [nomad("A", 1), nomad("B", 2)], (0, "AC2E-3"), (1, "C-N4OD"), route, mode="fuel")
    hauls = [s for s in out["sorties"] if s["kind"] == "haul"]
    assert sum(s["m3"] for s in hauls) == pytest.approx(550_000)
    first = hauls[0]
    assert first["pickup"] == "LBGI-2" and len(first["jfs"]) == 2       # 500k needs both
    assert all(jumps_of(first, r["pilot"])[0]["frm"] == "AC2E-3" for r in first["jfs"])
    # Later sorties start where the fleet is (the destination), not at home.
    for s in hauls[1:]:
        for r in s["jfs"]:
            assert jumps_of(s, r["pilot"])[0]["frm"] == "C-N4OD"
    # Every load goes to the destination; then everyone flies home, empty.
    for s in hauls:
        for r in s["jfs"]:
            js = [st for st in r["steps"] if st["kind"] == "jump" and st["loaded"]]
            assert js[-1]["to"] == "C-N4OD" and js[-1]["role"] == "destination"
            assert r["m3"] <= r["capacity"] + 1
    home = out["sorties"][-1]
    assert home["kind"] == "home" and {jumps_of(home, r["pilot"])[-1]["to"] for r in home["jfs"]} == {"AC2E-3"}
    assert not any(st["loaded"] for st in jumps_of(home))


def test_small_load_sends_one_jf_with_only_the_expanders_it_needs():
    out = plan([pick(4, (34, "Tritanium", 10_000_000, 0.01))],          # 100k m3
               [nomad("A", 1), nomad("B", 2)], (0, "AC2E-3"), (1, "C-N4OD"), route, mode="fuel")
    haul = out["sorties"][0]
    assert len(haul["jfs"]) == 1                                         # the other waits
    r = haul["jfs"][0]
    load = next(st for st in r["steps"] if st["kind"] == "load")
    assert load["ore"] == 0 and r["fit"] == "3 economizers"               # 100k fits the bare hull
    assert [st["role"] for st in r["steps"] if st["kind"] == "jump"] == ["mid 1", "pickup", "destination"]
    # Home: only the JF that flew.
    assert [x["pilot"] for x in out["sorties"][-1]["jfs"]] == [r["pilot"]]


def test_fatigue_builds_up_across_the_tour_and_is_shown_per_jump():
    pickups = [pick(4, (34, "Tritanium", 30_000_000, 0.01)), pick(5, (35, "Pyerite", 10_000_000, 0.01))]
    out = plan(pickups, [nomad("A", 1)], (0, "AC2E-3"), (1, "C-N4OD"), route, mode="fuel")
    js = [st for s in out["sorties"] for st in jumps_of(s)]
    assert js[0]["fatigue"] == pytest.approx(10 * (1 + js[0]["ly"] * 0.1), abs=0.1)
    assert all(st["cooldown"] >= 1 and st["fatigue"] <= 300 for st in js)
    times = [st["t"] for st in js]
    assert times == sorted(times)


def test_jfs_jumping_together_share_one_cyno():
    out = plan([pick(2, (34, "Tritanium", 60_000_000, 0.01))], [nomad("A", 1), nomad("B", 2)],
               (0, "AC2E-3"), (1, "C-N4OD"), route, mode="fuel")
    moves = [m for m in fleet_moves(out) if m["kind"] == "jump"]
    assert moves[0]["pilots"] == ["A", "B"]
    cy = cyno_plan(out, lambda a, b: 3)
    assert [c["system"] for c in cy][:2] == ["LBGI-2", "C-N4OD"]
    assert cy[0]["gates_from_prev"] is None and cy[1]["gates_from_prev"] == 3
    assert len(cy) == len({(c["sortie"], c["system"], round(c["t"], 1)) for c in cy})


def test_bulky_items_stay_whole_and_no_scraps():
    pickups = [pick(2, (21009, "Capital Armor Plates", 40, 10_000.0),
                    (34, "Tritanium", 10_000_000, 0.01))]
    out = plan(pickups, [nomad("A"), nomad("B", 2)], (0, "AC2E-3"), (1, "C-N4OD"), route, mode="fuel")
    loads = [st for s in out["sorties"] for st in steps(s) if st["kind"] == "load"]
    for st in loads:
        for i in st["items"]:
            if i["name"] == "Tritanium" and i["qty"] < 10_000_000:
                assert i["m3"] >= 1000
    assert sum(i["qty"] for st in loads for i in st["items"] if i["name"] == "Capital Armor Plates") == 40


def test_unreachable_and_too_big_are_reported():
    def no_5(a, b, prefer=None):
        return None if 5 in (a, b) else route(a, b)
    out = plan([pick(5, (34, "Tritanium", 100, 0.01)), pick(2, (99, "Titan", 1, 10_000_000.0))],
               [nomad("A")], (0, "AC2E-3"), (1, "C-N4OD"), no_5, mode="fuel")
    assert out["unreachable"] == ["006-L3"] and out["too_big"] == ["Titan at LBGI-2"]
    assert out["sorties"] == []


def test_same_item_from_two_contracts_is_one_line():
    p = pick(2, (34, "Tritanium", 1_000_000, 0.01), (34, "Tritanium", 500_000, 0.012))
    out = plan([p], [nomad("A")], (0, "AC2E-3"), (1, "C-N4OD"), route, mode="fuel")
    load = next(st for st in steps(out["sorties"][0]) if st["kind"] == "load")
    assert len(load["items"]) == 1 and load["items"][0]["qty"] == 1_500_000


def _big_job():
    return [pick(2, (34, "Tritanium", 90_000_000, 0.01)),       # 900k m3
            pick(3, (35, "Pyerite", 20_000_000, 0.01)),         # 200k
            pick(4, (36, "Mexallon", 30_000_000, 0.01)),        # 300k
            pick(5, (37, "Isogen", 10_000_000, 0.01))]          # 100k


def test_convoy_flies_together_biggest_pickup_first_with_fewer_cynos():
    fleet = [nomad("A", 1), nomad("B", 2), nomad("C", 3)]
    conv = plan(_big_job(), fleet, (0, "AC2E-3"), (1, "C-N4OD"), route, mode="convoy")
    fuel = plan(_big_job(), fleet, (0, "AC2E-3"), (1, "C-N4OD"), route, mode="fuel")
    assert conv["mode"] == "convoy"
    hauls = [s for s in conv["sorties"] if s["kind"] == "haul"]
    assert hauls[0]["pickup"] == "LBGI-2"                      # the most m3
    assert sum(s["m3"] for s in hauls) == pytest.approx(1_500_000)
    # Every jump in a sortie is made by all its JFs at the same moment: one cyno each.
    for s in conv["sorties"]:
        per = [[(st["to_id"], st["t"]) for st in r["steps"] if st["kind"] == "jump"] for r in s["jfs"]]
        assert all(p == per[0] for p in per)
    assert conv["totals"]["cyno_lights"] < fuel["totals"]["cyno_lights"]
    assert conv["totals"]["cyno_lights"] == len(cyno_plan(conv))


def test_convoy_refits_jfs_that_load_later_and_sends_only_whats_needed():
    out = plan([pick(4, (34, "Tritanium", 5_000_000, 0.01))],              # 50k: one JF
               [nomad("A", 1), nomad("B", 2)], (0, "AC2E-3"), (1, "C-N4OD"), route, mode="convoy")
    assert len(out["sorties"][0]["jfs"]) == 1


def test_routes_prefer_systems_that_already_have_a_cyno():
    from app.services.jump import Graph, shortest
    from app.models import MapSystem
    LYM = 9_460_730_472_580_800

    def ms(i, x, z):
        return MapSystem(system_id=i, name=f"S{i}", constellation_id=1, region_id=1,
                         security=-0.5, x=x * LYM, y=0.0, z=z * LYM)
    a, b, m1, m2 = ms(1, 0, 0), ms(2, 12, 0), ms(3, 6, 0.1), ms(4, 6, -0.2)
    g = Graph([a, b, m1, m2], 5.0)
    assert shortest(g, a, {2}, 7)[0][0].system_id == 3          # shortest LY
    assert shortest(g, a, {2}, 7, prefer={4})[0][0].system_id == 4


# ------------------------------------------------------------------ saved plans (DB)

import asyncio  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402

from sqlalchemy import select  # noqa: E402

from tests.test_bulk import ISSUER, _map, _store, bulk_raw  # noqa: E402
from tests.test_characters import client  # noqa: E402,F401
from tests.test_contract_sync import CORP  # noqa: E402
from tests.test_db_locking import seeded  # noqa: E402,F401


def _job_with_items(db):
    from app.models import BulkJob, Contract, ContractItem
    from app.services import bulk
    _map(db)
    _store(db, [bulk_raw(1, 5001, 30, status="finished", volume=400_000.0),
                bulk_raw(2, 5002, 25, volume=20_000.0)])
    db.add_all([ContractItem(record_id=11, contract_id=1, type_id=34, quantity=40_000_000,
                             is_included=True, unit_value=4.0),
                ContractItem(record_id=21, contract_id=2, type_id=35, quantity=2_000_000,
                             is_included=True, unit_value=10.0)])
    bulk.assign_jobs(db, list(db.scalars(select(Contract))))
    for c in db.scalars(select(Contract)):
        bulk._value_contract(db, c, {34: 4.0, 35: 10.0})
    db.commit()
    return db.scalars(select(BulkJob)).one()


def _fakes(monkeypatch):
    from app.services import bulk_plan, jump

    async def vols(type_ids):
        return {34: 0.01, 35: 0.01}

    def profs(db, enabled_only=False):
        return [nomad("Hauler A", 101), nomad("Hauler B", 102)]
    monkeypatch.setattr(bulk_plan, "fill_unit_volumes", vols)
    monkeypatch.setattr(jump, "profiles", profs)
    # LJ-TZW=11, Y-2ANO=12 in _map; hubs AC2E-3=1, C-N4OD=2.
    pos = {1: 0, 2: 10, 11: 12, 12: 1}
    names = {1: "AC2E-3", 2: "C-N4OD", 11: "LJ-TZW", 12: "Y-2ANO"}

    def fake_route(db, p):
        def r(a, b, prefer=None):
            if a == b:
                return Hop(0, [], [])
            d = abs(pos[a] - pos[b])
            return Hop(1, [d], [], [b], [names[b]], [-0.3])
        return r
    monkeypatch.setattr(bulk_plan, "_route_fn", fake_route)


@pytest.mark.skip(reason="per-job planner page replaced; the new planner comes in phase 3")
def test_plan_saves_ticks_and_replans_keeping_started_trips(client, seeded, monkeypatch):
    from app.models import BulkJob
    from app.services import bulk_plan
    job = _job_with_items(seeded)
    _fakes(monkeypatch)
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Fewest cyno moves" in page and "Least fuel" in page and 'class="card all-items"' in page and "<details" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post(f"/contracts/bulk/{job.id}/plan", data={"csrf": csrf})
    seeded.expire_all()
    job = seeded.get(BulkJob, job.id)
    data = json.loads(job.plan.data)
    assert data["version"] == 2 and data["base"] == "AC2E-3" and data["dest"] == "C-N4OD"
    assert data["mode"] == "convoy" and data["alt"]["mode"] == "fuel"
    hauls = [s for s in data["sorties"] if s["kind"] == "haul"]
    assert sum(s["m3"] for s in hauls) == pytest.approx(420_000)
    first = hauls[0]
    j0 = bulk_plan.steps(first)[0]
    assert j0["frm"] == "AC2E-3" and j0["kind"] == "jump" and not j0["loaded"]

    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Sortie 1" in page and "Load at" in page and "Re-plan" in page
    assert "Cyno plan" in page and 'id="jmap"' in page and "fatigue" in page
    assert "Copy load" not in page and "fuel for the plan" in page and "Use this" in page
    # Tick the first sortie's first jump in the background.
    step = j0["id"]
    r = client.post(f"/contracts/bulk/{job.id}/step", data={"csrf": csrf, "step": step, "done": 1},
                    headers={"X-Requested-With": "fetch"})
    assert r.json() == {"ok": True, "done": 1}
    seeded.expire_all()
    assert seeded.get(BulkJob, job.id).status == "hauling"

    # Change the destination: the plan is out of date; re-planning keeps the started sortie
    # and continues from where its JFs ended up.
    job = seeded.get(BulkJob, job.id)
    job.dest_system_id, job.dest_override = 1, True
    seeded.commit()
    assert "The job changed since this plan" in client.get(f"/contracts/bulk/{job.id}").text
    client.post(f"/contracts/bulk/{job.id}/plan", data={"csrf": csrf})
    seeded.expire_all()
    data2 = json.loads(seeded.get(BulkJob, job.id).plan.data)
    assert data2["sorties"][0]["id"] == first["id"] and data2["sorties"][0].get("kept")
    assert step in json.loads(seeded.get(BulkJob, job.id).plan.done)
    # The kept sortie's cargo isn't planned twice.
    assert sum(s["m3"] for s in data2["sorties"] if s["kind"] == "haul") == pytest.approx(420_000)
    nxt = [s for s in data2["sorties"] if not s.get("kept")]
    if nxt and nxt[0]["kind"] == "haul":
        flew = {r["pilot_id"] for r in first["jfs"]}
        for r in nxt[0]["jfs"]:
            if r["pilot_id"] in flew:
                assert bulk_plan.steps({"jfs": [r]})[0]["frm"] == "C-N4OD"
    assert "Still there" in client.get(f"/contracts/bulk/{job.id}").text


@pytest.mark.skip(reason="per-job planner page replaced; the new planner comes in phase 3")
def test_old_plans_ask_for_a_replan(client, seeded, monkeypatch):
    from app.db import utcnow
    from app.models import BulkPlan
    job = _job_with_items(seeded)
    seeded.add(BulkPlan(job_id=job.id, data=json.dumps({"trips": [], "totals": {}}), done="[]",
                        fingerprint="x", created_at=utcnow(), updated_at=utcnow()))
    seeded.commit()
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "made by the old trip planner" in page


@pytest.mark.skip(reason="per-job planner page replaced; the new planner comes in phase 3")
def test_costs_ladder_and_use_this(client, seeded, monkeypatch):
    from app.db import utcnow
    from app.models import BulkJob, MarketPrice
    job = _job_with_items(seeded)
    _fakes(monkeypatch)
    seeded.add(MarketPrice(type_id=16274, jita_buy=600.0, source="fuzzwork", updated_at=utcnow()))
    seeded.commit()

    async def no_prices(type_ids):
        return None
    from app.services import prices
    monkeypatch.setattr(prices, "ensure", no_prices)
    page = client.get(f"/contracts/bulk/{job.id}").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post(f"/contracts/bulk/{job.id}/plan", data={"csrf": csrf})
    client.post(f"/contracts/bulk/{job.id}/pricing", data={"csrf": csrf, "isk_per_jump": "5m",
                                                           "risk_pct": "1"})
    from app.services import bulk_plan
    seeded.expire_all()
    job = seeded.get(BulkJob, job.id)
    c = bulk_plan.costs(seeded, job, json.loads(job.plan.data))
    fuel = sum(n for _name, n, _isk in c["fuel"])
    assert c["fuel_isk"] == pytest.approx(fuel * 600.0)
    assert c["time_isk"] == pytest.approx(5e6 * c["jumps"])
    assert c["risk_isk"] == pytest.approx(0.01 * job.value_isk)
    assert [r["pct"] for r in c["ladder"]] == [15, 25, 50, 100]
    assert c["ladder"][0]["reward"] == pytest.approx(c["total"] * 1.15)
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Operating cost" in page and "+100%" in page and "Use this" in page
    pick = c["ladder"][1]["reward"]
    client.post(f"/contracts/bulk/{job.id}/pricing", data={"csrf": csrf, "use": str(round(pick))})
    seeded.expire_all()
    assert seeded.get(BulkJob, job.id).agreed_reward_isk == pytest.approx(round(pick))


def test_return_contract_is_spotted_and_closes_the_job(db):
    from app.models import BulkJob, Contract
    from app.services import bulk
    _store(db, [bulk_raw(1, 5001, 120, status="finished",
                         date_completed="2026-11-01T00:00:00Z")])
    bulk.assign_jobs(db, list(db.scalars(select(Contract))))
    db.commit()
    job = db.scalars(select(BulkJob)).one()
    now = "2099-01-01T00:00:00Z"
    ret = {"contract_id": 777, "type": "item_exchange", "status": "outstanding",
           "issuer_id": 2112000001, "issuer_corporation_id": CORP, "for_corporation": True,
           "assignee_id": ISSUER, "price": 1.5e9, "date_issued": now}
    other = dict(ret, contract_id=778, assignee_id=12345)          # someone else
    assert bulk.match_returns(db, CORP, [ret, other]) == 1
    db.commit()
    job = db.get(BulkJob, job.id)
    assert (job.return_contract_id, job.return_status, job.paid_at) == (777, "outstanding", None)
    # The requester accepts it: delivered, paid, earned = the price.
    bulk.match_returns(db, CORP, [dict(ret, status="finished", date_completed=now)])
    db.commit()
    job = db.get(BulkJob, job.id)
    assert job.status == "delivered" and job.paid_at and job.earned_isk == 1.5e9
    from app.services.home import bulk_earnings
    from datetime import datetime, timezone
    assert bulk_earnings(db, datetime(2000, 1, 1, tzinfo=timezone.utc)) == [(job.paid_at, 1.5e9)]


def test_replan_for_least_fuel_switches_mode(client, seeded, monkeypatch):
    from app.models import BulkJob
    job = _job_with_items(seeded)
    _fakes(monkeypatch)
    page = client.get(f"/contracts/bulk/{job.id}").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    client.post(f"/contracts/bulk/{job.id}/plan", data={"csrf": csrf, "mode": "fuel"})
    seeded.expire_all()
    data = json.loads(seeded.get(BulkJob, job.id).plan.data)
    assert data["mode"] == "fuel" and data["alt"]["mode"] == "convoy"
    client.post(f"/contracts/bulk/{job.id}/plan", data={"csrf": csrf})      # keeps the mode
    seeded.expire_all()
    assert json.loads(seeded.get(BulkJob, job.id).plan.data)["mode"] == "fuel"


@pytest.mark.skip(reason="per-job planner page replaced; the new planner comes in phase 3")
def test_plan_only_the_contracts_chosen_for_today(client, seeded, monkeypatch):
    from app.models import BulkJob
    from app.services import bulk_plan
    job = _job_with_items(seeded)
    _fakes(monkeypatch)
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "Contracts in this plan" in page and 'name="c" value="1"' in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    # Leave contract 2 (Y-2ANO) for another day and plan the rest.
    client.post(f"/contracts/bulk/{job.id}/selection", data={"csrf": csrf, "c": ["1"], "plan": "convoy"})
    seeded.expire_all()
    job = seeded.get(BulkJob, job.id)
    assert bulk_plan.skipped(seeded, job.id) == {2}
    data = json.loads(job.plan.data)
    assert data["skipped"] == [2]
    assert sum(s["m3"] for s in data["sorties"] if s["kind"] == "haul") == pytest.approx(400_000)
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "1 of 2" in page and "The job changed since this plan" not in page
    # Bring it back: the plan is now out of date until re-planned.
    client.post(f"/contracts/bulk/{job.id}/selection", data={"csrf": csrf, "c": ["1", "2"]})
    seeded.expire_all()
    assert bulk_plan.skipped(seeded, job.id) == set()
    assert "The job changed since this plan" in client.get(f"/contracts/bulk/{job.id}").text


def test_econs_until_the_load_needs_ore_and_light_pickup_first():
    # 100k at LBGI-2 and 200k at WMH-SO, one Nomad (bare hull 165k). The 200k is the main
    # pickup, but the 100k fits the bare hull, so it's picked up first on economizers and
    # the JF refits ORE expanders at WMH-SO, where the load outgrows the hull.
    out = plan([pick(2, (34, "Tritanium", 10_000_000, 0.01)), pick(3, (35, "Pyerite", 20_000_000, 0.01))],
               [nomad("A", 1)], (0, "AC2E-3"), (1, "C-N4OD"), route, mode="fuel")
    r = out["sorties"][0]["jfs"][0]
    loads = [st for st in r["steps"] if st["kind"] == "load"]
    assert [x["location"] for x in loads] == ["LBGI-2 - Athanor", "WMH-SO - Athanor"]
    assert loads[0]["refit"] is None and loads[0]["ore"] == 0            # still economizers
    assert loads[1]["refit"] == "3 ORE expanders" and loads[1]["ore"] == 3
    js = [st for st in r["steps"] if st["kind"] == "jump"]
    assert [j["ore"] for j in js] == [0, 0, 3]                            # empty, 100k, 300k
    assert [j["loaded"] for j in js] == [False, True, True]


def test_convoy_jf_that_loads_later_keeps_economizers_until_then():
    # 500k at LBGI-2 needs two Nomads; the second only fills up at the next pickup.
    fleet = [nomad("A", 1), nomad("B", 2)]
    out = plan([pick(2, (34, "Tritanium", 34_000_000, 0.01)), pick(3, (35, "Pyerite", 25_000_000, 0.01))],
               fleet, (0, "AC2E-3"), (1, "C-N4OD"), route, mode="convoy")
    s = out["sorties"][0]
    assert not [st for st in steps(s) if st["kind"] == "refit"]          # no refit-then-jump
    for r in s["jfs"]:
        js = [st for st in r["steps"] if st["kind"] == "jump"]
        assert js[0]["ore"] == 0 and not js[0]["loaded"]                  # out on economizers
        loads = [st for st in r["steps"] if st["kind"] == "load"]
        before_first_load = [st for st in r["steps"][:r["steps"].index(loads[0])] if st["kind"] == "jump"]
        assert all(st["ore"] == 0 for st in before_first_load)


def test_jump_planner_bulk_haul_picks_contracts_and_plans_a_tour(client, seeded, monkeypatch):
    from app.services import bulk_plan
    _job_with_items(seeded)
    _fakes(monkeypatch)
    page = client.get("/jump?tab=haul").text
    assert "Bulk contracts" in page and "LJ-TZW" in page and 'name="c" value="1"' in page
    assert "Or paste items" in page
    assert 'id="tracker"' in page and "Contracts tracker" in page and "stage-" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/jump/bulk/plan", data={"csrf": csrf, "c": ["2"], "dest": "2", "mode": "convoy"},
                    follow_redirects=False)
    assert r.headers["location"] == "/jump?tab=haul#tour"
    seeded.expire_all()
    st = bulk_plan.free_state(seeded)
    assert st["contracts"] == [2] and st["plan"]["dest"] == "C-N4OD"
    hauls = [s for s in st["plan"]["sorties"] if s["kind"] == "haul"]
    assert sum(s["m3"] for s in hauls) == pytest.approx(20_000)        # only the one picked
    page = client.get("/jump?tab=haul").text
    assert 'id="tour"' in page and "Cyno plan" in page and 'id="jmap"' in page and "Sortie 1" in page
    assert 'action="/jump/bulk/trip"' in page and "What to charge" in page and "total cost" in page
    assert "job-split" in page and "+25%" in page
    # Tick a whole trip; set pricing defaults; take a job's suggested charge.
    sid = st["plan"]["sorties"][0]["id"]
    client.post("/jump/bulk/trip", data={"csrf": csrf, "sortie": sid, "done": 1})
    seeded.expire_all()
    assert set(x["id"] for x in bulk_plan.steps(st["plan"]["sorties"][0])) <= set(bulk_plan.free_state(seeded)["done"])
    client.post("/jump/bulk/trip", data={"csrf": csrf, "sortie": sid, "done": 0})
    client.post("/jump/bulk/pricing", data={"csrf": csrf, "isk_per_jump": "5m", "risk_pct": "1"})
    seeded.expire_all()
    assert bulk_plan.pricing_settings(seeded) == {"isk_per_jump": 5e6, "risk_pct": 1.0}
    from app.models import BulkJob, Contract
    jid = seeded.get(Contract, 2).job_id
    client.post("/jump/bulk/pricing", data={"csrf": csrf, "job_id": jid, "use": "123000000"})
    seeded.expire_all()
    assert seeded.get(BulkJob, jid).agreed_reward_isk == 123e6
    price = bulk_plan.tour_pricing(seeded, bulk_plan.free_state(seeded)["plan"], [2])
    assert price["time_isk"] == 5e6 * price["jumps"] and len(price["jobs"]) == 1
    assert abs(price["jobs"][0]["cost"] - price["total"]) < 1          # one job: it pays it all
    assert "Includes the leg to" in page and "Leave it out" in page
    # Stop at the drop-off: re-plan keeps the contracts and mode, and offers the leg home.
    client.post("/jump/bulk/plan", data={"csrf": csrf, "mode": "convoy", "finish": "stay"})
    seeded.expire_all()
    st2 = bulk_plan.free_state(seeded)
    assert st2["finish"] == "stay" and st2["contracts"] == [2] and st2["plan"]["home_leg"]["optional"]
    assert all(s["kind"] == "haul" for s in st2["plan"]["sorties"])
    page2 = client.get("/jump?tab=haul").text
    assert "Add it" in page2 and "→ stay" in page2
    # Start somewhere else: typed system; the JFs begin the tour there.
    client.post("/jump/bulk/plan", data={"csrf": csrf, "mode": "convoy", "start_sys": "C-N4OD"})
    seeded.expire_all()
    st3 = bulk_plan.free_state(seeded)
    assert st3["plan"]["start"] == "C-N4OD" and isinstance(st3["start"], int)
    page3 = client.get("/jump?tab=haul").text
    assert "C-N4OD → C-N4OD" in page3 and 'class="loc-card"' in page3 and "1</strong> contract" in page3
    client.post("/jump/bulk/plan", data={"csrf": csrf, "mode": "convoy", "finish": "home", "start": "home"})
    seeded.expire_all()
    step = bulk_plan.steps(hauls[0])[0]["id"]
    assert client.post("/jump/bulk/step", data={"csrf": csrf, "step": step, "done": 1},
                       headers={"X-Requested-With": "fetch"}).json() == {"ok": True, "done": 1}
    client.post("/jump/bulk/clear", data={"csrf": csrf})
    seeded.expire_all()
    assert bulk_plan.free_state(seeded) == {}


def test_split_stacks_only_lists_what_spans_more_than_one_hold():
    data = {"sorties": [{"jfs": [
        {"steps": [{"kind": "load", "at": "LBGI-2", "at_id": 2, "items": [
            {"type_id": 1, "name": "Maelstrom", "qty": 6}, {"type_id": 2, "name": "Tritanium", "qty": 10}]}]},
        {"steps": [{"kind": "load", "at": "LBGI-2", "at_id": 2, "items": [{"type_id": 1, "name": "Maelstrom", "qty": 6}]}]}]},
        {"jfs": [{"steps": [{"kind": "load", "at": "LBGI-2", "at_id": 2, "items": [{"type_id": 1, "name": "Maelstrom", "qty": 2}]}]}]}]}
    assert bulk_plan_split(data) == [{"name": "Maelstrom", "system": "LBGI-2", "total": 14, "parts": [6, 6, 2]}]


def bulk_plan_split(data):
    from app.services.bulk_plan import split_stacks
    return split_stacks(data)


@pytest.mark.parametrize("mode", ["fuel", "convoy"])
def test_finish_home_at_drop_off_or_elsewhere_and_the_leg_home_is_priced(mode):
    def go(finish):
        return plan([pick(4, (34, "Tritanium", 10_000_000, 0.01))], [nomad("A")],
                    (0, "AC2E-3"), (1, "C-N4OD"), route, mode=mode, finish=finish)
    home, stay, other = go(None), go("stay"), go((5, "006-L3"))
    # Home (as before): the last sortie flies back and is part of the totals.
    assert home["sorties"][-1]["kind"] == "home" and home["finish"] == "AC2E-3"
    assert not home["home_leg"]["optional"] and home["home_leg"]["jumps"] == 1
    # At the drop-off: no home sortie, but its cost is there to see what it would add.
    assert all(s["kind"] == "haul" for s in stay["sorties"]) and stay["finish"] == "C-N4OD"
    leg = stay["home_leg"]
    assert leg["optional"] and leg["to"] == "AC2E-3"
    assert stay["totals"]["jumps"] + leg["jumps"] == home["totals"]["jumps"]
    fuel = lambda t: sum(t["fuel_by_type"].values())
    assert fuel(stay["totals"]) + fuel(leg) == fuel(home["totals"])
    # Somewhere else: the last leg goes there instead.
    last = other["sorties"][-1]
    assert other["finish"] == "006-L3" and jumps_of(last)[-1]["to"] == "006-L3"
    assert other["home_leg"]["to"] == "006-L3" and other["finish_mode"] == "custom"


def test_tour_can_start_where_the_jfs_are():
    out = plan([pick(4, (34, "Tritanium", 10_000_000, 0.01))], [nomad("A", 1), nomad("B", 2)],
               (0, "AC2E-3"), (1, "C-N4OD"), route, mode="fuel",
               state={"1": {"pos_id": 1, "pos": "C-N4OD"}, "2": {"pos_id": 1, "pos": "C-N4OD"}})
    assert out["start"] == "C-N4OD"
    first = [s for s in out["sorties"] if s["kind"] == "haul"][0]
    assert all(jumps_of(first, r["pilot"])[0]["frm"] == "C-N4OD" for r in first["jfs"])

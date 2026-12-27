"""Audit phase A (security and wrong numbers): what was fixed stays fixed."""
import pytest

from tests.test_characters import client, seeded      # noqa: F401 (fixtures)
from tests.test_manufacturing import _as_logged_in_pilot   # noqa: F401  (pages run as the test pilot)


# ------------------------------------------------------------------ S5: return addresses

def test_a_return_address_is_only_ever_a_path_on_this_site():
    from app.security import local_path
    for good in ("/hauling-v2", "/contracts/bulk/7?tab=plan#top", "/discord/customers#g3"):
        assert local_path(good, "/x") == good
    for bad in ("//evil.example", "/\\evil.example", "/\t/evil.example", "/\n/evil.example", "/a\\b",
                "https://evil.example", "evil.example", "\\\\evil.example", "", None):
        assert local_path(bad, "/x") == "/x", repr(bad)


# ------------------------------------------------------------------ M1: science jobs in an Engineering Complex

def test_science_jobs_get_the_structures_own_bonus_on_top_of_its_rigs(client, seeded):
    """An Engineering Complex cuts research and invention by itself (Raitaru 15% time and 3%
    ISK, Sotiyo 30% and 5%) and its rigs multiply on top. A Refinery gives science nothing."""
    from app.db import utcnow
    from app.models import CostIndex, MapSystem
    from app.models.manufacturing import MfgStructure, SdeType
    from app.services import invention_advisor as adv, mfg, research_cost as rc
    from tests.test_invention import T1BP, T2BP, _seed_research
    _seed_research(seeded)                                   # EIV 10 000 (1000 x 10)
    seeded.merge(MapSystem(system_id=30000142, name="Jita", constellation_id=1, region_id=1, region_name="The Forge",
                           security=0.9, x=0, y=0, z=0, sx=0, sy=0))
    for tid, name in ((35825, "Raitaru"), (35827, "Sotiyo"), (35835, "Athanor")):
        seeded.merge(SdeType(type_id=tid, name=name, group_id=1, published=True))
    seeded.add(CostIndex(system_id=30000142, activity="invention", cost_index=0.0285, updated_at=utcnow()))
    mfg.save_settings(seeded, {"hubs": ["Jita"], "build_hub": "Jita"})
    lab = MfgStructure(structure_id=1, name="Lab", type_id=35825, system_id=30000142, tax=1.0, research_rig="t2",
                       pinned_research=True)
    seeded.add(lab)
    seeded.commit()
    mfg.clear_caches()
    none = {"metallurgy": 0, "research": 0, "advind": 0}

    fac = rc.facility(seeded, "Jita")
    assert (fac["hull"], fac["role_time"], fac["role_cost"]) == ("Raitaru", 15.0, 3.0)
    assert fac["rig_time"] == pytest.approx(24.0) and fac["rig_cost"] == pytest.approx(12.0)       # high-sec: rigs x 1.0
    assert fac["time"] == pytest.approx((1 - 0.85 * 0.76) * 100) and fac["cost"] == pytest.approx((1 - 0.97 * 0.88) * 100)
    plain = rc.evaluate(seeded, T2BP, None, none, time_bonus=0, cost_bonus=0, tax=0, index_pct=2.0)
    here = rc.evaluate(seeded, T2BP, None, none, index_pct=2.0, hub="Jita")
    assert here["me_s"] == pytest.approx(plain["me_s"] * 0.85 * 0.76)
    assert here["te_s"] == pytest.approx(plain["te_s"] * 0.85 * 0.76)
    ratio = 256000 / 105                                     # ME 0 -> 10; the index part gets both bonuses, tax and SCC none
    assert here["plan"].me[-1].cum_isk == pytest.approx(10_000 * 0.02 * ratio * (0.02 * 0.97 * 0.88 + 0.01 + 0.04))
    ev = adv.evaluate(seeded, T1BP)                          # the invention fee, the same way
    assert ev["fee"] == pytest.approx(10_000 * 0.02 * (0.0285 * 0.97 * 0.88 + 0.01 + 0.04))
    assert ev["fee_at"]["bonus"] == pytest.approx((1 - 0.97 * 0.88) * 100)
    page = client.get(f"/industry/invention/research?bp={T2BP}&index=2&hub=Jita").text
    assert "Raitaru −15% time and −3% cost, rigs T2 −24.0% and −12.0%" in page and "(structure, rigs, implants)" in page
    assert "for the structure and its rigs" in client.get(f"/industry/invention/calc?bp={T1BP}").text

    lab.type_id = 35827                                      # a Sotiyo
    seeded.commit()
    mfg.clear_caches()
    fac = rc.facility(seeded, "Jita")
    assert (fac["role_time"], fac["role_cost"]) == (30.0, 5.0)
    assert rc.evaluate(seeded, T2BP, None, none, index_pct=2.0, hub="Jita")["me_s"] == pytest.approx(plain["me_s"] * 0.70 * 0.76)

    lab.type_id = 35835                                      # a Refinery: its rigs, nothing of its own
    seeded.commit()
    mfg.clear_caches()
    fac = rc.facility(seeded, "Jita")
    assert (fac["hull"], fac["role_time"], fac["role_cost"]) == ("Athanor", 0.0, 0.0)
    assert fac["time"] == pytest.approx(24.0) and fac["cost"] == pytest.approx(12.0)


# ------------------------------------------------------------------ L4: a finished job holds its slot until delivered

def test_a_finished_job_waiting_for_delivery_is_not_a_free_slot(client, seeded, monkeypatch):
    """A job that is done but not delivered (or paused) still holds its slot in game. It is no
    longer counted as free; the slot plan takes it as a slot that frees now, once, and keeps
    every running job's own end time."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import Character, IndustryJob
    from app.services import industry, mfg, mfg_slots
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import _naglfar_x2, _skills
    _naglfar_x2(client, seeded, monkeypatch)
    a, b = CHARS
    seeded.get(Character, a).track_slots = True
    seeded.get(Character, b).track_slots = False
    _skills(seeded, a, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 3, "Reactions": 5,
                        "Capital Ship Construction": 3})
    seeded.commit()
    cap = next(r for r in industry.character_overview(seeded) if r.character.character_id == a).capacity["manufacturing"]
    assert cap >= 4
    now = utcnow()

    def job(i, status, hours):
        return IndustryJob(job_id=70 + i, owner_type="character", owner_id=a, installer_id=a, activity_id=1,
                           blueprint_type_id=999, product_type_id=998, runs=1, status=status,
                           start_date=now - timedelta(hours=30), end_date=now + timedelta(hours=hours))
    # one finished and waiting, one paused, the rest but one running: a single slot is really empty
    seeded.add_all([job(0, "ready", -1), job(1, "paused", 5)] + [job(2 + i, "active", 2 + i) for i in range(cap - 3)])
    seeded.commit()
    row = next(r for r in industry.character_overview(seeded) if r.character.character_id == a)
    assert row.used["manufacturing"] == cap - 1 and row.free("manufacturing") == 1
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    me = next(x for x in mfg_slots.plan_slots(seeded, res.plan, res.names).builders if x.character.character_id == a)
    frees = sorted(me.frees["manufacturing"])
    assert me.slots["manufacturing"] == 1 and len(frees) == cap - 1          # every held slot, once
    assert frees[:2] == [0.0, 0.0]                                           # the finished and the paused one: now
    longest = (2 + cap - 4) * 3600
    assert longest - 120 < frees[-1] < longest + 5                           # the last running job keeps its end time


# ------------------------------------------------------------------ L6: a cancelled job

def test_a_cancelled_job_stops_counting_towards_a_started_build(client, seeded, monkeypatch):
    """A job pulled in game before its end no longer counts as installed: the build is open
    again and holds its parts again, while the fee it cost stays in the build's actual fees.
    When the game's list only came back short for one sync, the job counts again."""
    from datetime import timedelta
    from sqlalchemy import select
    from app.db import utcnow
    from app.models import JobHistory
    from app.services import industry, planner
    from tests.test_manufacturing import GEL, HULL, PART, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two Naglfars"})
    seeded.expire_all()
    now = utcnow()

    def job(jid, product, runs, cost, activity=1):
        return {"job_id": jid, "installer_id": 1, "activity_id": activity, "blueprint_type_id": product + 1000,
                "product_type_id": product, "runs": runs, "cost": cost, "status": "active", "facility_id": 60,
                "start_date": (now + timedelta(minutes=1)).isoformat(), "end_date": (now + timedelta(days=9)).isoformat()}

    def sync(rows):
        industry._replace_jobs(seeded, "character", 1, rows)
        seeded.commit()
        changed = planner.observe(seeded)
        seeded.commit()
        return changed, planner.started(seeded)[0]

    def status(jid):
        return seeded.scalar(select(JobHistory.status).where(JobHistory.job_id == jid))

    plates, gel, hulls = job(501, PART, 20, 900_000.0), job(502, GEL, 1, 50_000.0, activity=11), job(503, HULL, 2, 4_000_000.0)
    changed, b = sync([plates, gel, hulls])
    assert changed and b["done"] and planner.progress(b)["pct"] == 100 and planner.reserved(seeded) == {}

    # The hull job leaves the game's list nine days early: cancelled.
    changed, b = sync([plates, gel])
    assert status(503) == "cancelled" and changed
    assert not b["done"] and "503" not in b["seen"] and b["cancelled"] == {"503": [HULL, 2]}
    p = planner.progress(b)
    assert p["installed"] == p["runs"] - 2 and p["jobs_left"] == 1
    assert planner.held_by(b).get(PART) == 20                       # the plates are held for the hulls again
    a = planner.actuals(seeded, [b])[b["id"]]
    assert (a["jobs"], a["cancelled"]) == (2, 1) and a["fees"] == pytest.approx(900_000 + 50_000 + 4_000_000)
    assert seeded.scalar(select(JobHistory.build_id).where(JobHistory.job_id == 503)) == b["id"]     # the fee stays with the build
    assert "Cancelled in game" in client.get("/industry/planner").text
    assert not planner.observe(seeded)                              # and nothing moves a second time

    # The list had only come back short: the job is there again, and counts again.
    changed, b = sync([plates, gel, hulls])
    assert changed and status(503) == "active" and b["done"] and "cancelled" not in b and b["seen"]["503"] == [HULL, 2]
    a = planner.actuals(seeded, [b])[b["id"]]
    assert (a["jobs"], a["cancelled"]) == (3, 0) and a["fees"] == pytest.approx(900_000 + 50_000 + 4_000_000)

    # Really cancelled, and installed again as a new job: done, with both fees paid.
    changed, b = sync([plates, gel])
    assert not b["done"]
    changed, b = sync([plates, gel, job(504, HULL, 2, 4_100_000.0)])
    assert b["done"] and set(b["seen"]) == {"501", "502", "504"} and set(b["cancelled"]) == {"503"}
    a = planner.actuals(seeded, [b])[b["id"]]
    assert (a["jobs"], a["cancelled"]) == (3, 1) and a["fees"] == pytest.approx(900_000 + 50_000 + 4_000_000 + 4_100_000)

    # A job that leaves the list a moment before its end was delivered on the dot (the server's
    # clock runs a little behind): the history may call it cancelled, the build keeps it.
    ending = dict(plates, end_date=(utcnow() + timedelta(minutes=3)).isoformat())
    changed, b = sync([ending, gel, job(504, HULL, 2, 4_100_000.0)])
    changed, b = sync([gel, job(504, HULL, 2, 4_100_000.0)])
    assert status(501) == "cancelled" and "501" in b["seen"] and b["done"]


# ------------------------------------------------------------------ L1: a material with no price

def test_a_material_with_no_price_holds_the_profit_and_says_so(client, seeded, monkeypatch):
    """No Jita price, no CCP average and no fixed price: the material used to count as 0 and
    lift the profit without a word. Now the profit is held, the Build page, the Overview and
    the Prices page name it, and a fixed buy price brings the figure back."""
    from sqlalchemy import delete
    from app.models import AdjustedPrice, MarketPrice
    from app.services import mfg, planner
    from tests.test_manufacturing import GAS, HULL, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})
    seeded.expire_all()
    data = lambda: mfg.project_data(mfg.draft(seeded))
    before = mfg.compute(seeded, data())
    assert before.profit is not None and before.unpriced_mats == []
    assert "has no price" not in client.get("/industry/build/plan").text

    seeded.execute(delete(MarketPrice).where(MarketPrice.type_id == GAS))
    seeded.execute(delete(AdjustedPrice).where(AdjustedPrice.type_id == GAS))
    seeded.commit()
    mfg.clear_caches()
    res = mfg.compute(seeded, data())
    assert res.unpriced_mats == [GAS] and GAS not in res.price
    assert res.total_before < before.total_before               # it counts as 0, which is why
    assert res.profit is None                                   # the profit is not shown
    assert planner.ladder(res, data())["unpriced_mats"] == [GAS]
    page = client.get("/industry/build/plan").text
    assert "Atmospheric Gases has no price" in page and 'href="/industry/build/settings#st-buying"' in page
    assert "Atmospheric Gases has no price" in client.get("/industry/build/buy").text       # on every step
    assert "1 material with no price" in client.get("/industry/overview").text
    prices_page = client.get("/industry/build/prices").text
    assert "1 with no price" in prices_page and "Counted as 0" in prices_page
    assert "1 material with no price" in client.get("/industry/manufacturing").text      # never "set a sale price"

    s = mfg.settings(seeded)
    mfg.save_settings(seeded, {"fixed_buy": {**(s.get("fixed_buy") or {}), f"t{GAS}": 60.0}})
    seeded.commit()
    mfg.clear_caches()
    fixed = mfg.compute(seeded, data())
    assert fixed.unpriced_mats == [] and fixed.profit is not None
    assert "has no price" not in client.get("/industry/build/plan").text


# ------------------------------------------------------------------ L2: how old the prices are

def test_the_build_page_says_how_old_its_prices_are(client, seeded, monkeypatch):
    """A price older than an hour is used and read again in the background. The page says
    how old the oldest one is, on every step, instead of showing the figures as if fresh."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import MarketPrice
    from app.services import mfg
    from tests.test_manufacturing import HULL, TRIT, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})
    fresh = client.get("/industry/build/buy").text
    assert " old</a>" not in fresh                       # every price in use was read this hour: no warning
    assert '"Prices", "' in fresh.replace("&#34;", '"') and "the oldest Jita price used" in fresh      # the age is on the hover
    seeded.get(MarketPrice, TRIT).updated_at = utcnow() - timedelta(days=3, hours=2)
    seeded.commit()
    mfg.clear_caches()
    for step in ("plan", "buy", "sell"):
        page = client.get(f"/industry/build/{step}").text
        assert "prices 3d old" in page and "Oldest Jita price" in page and "3d 2h ago" in page, step
    seeded.get(MarketPrice, TRIT).updated_at = utcnow() - timedelta(hours=5)
    seeded.commit()
    mfg.clear_caches()
    assert "prices 5h old" in client.get("/industry/build/buy").text


# ------------------------------------------------------------------ L5: no cost index

def test_a_job_priced_without_a_cost_index_is_flagged(client, seeded, monkeypatch):
    """With no index from ESI and none typed, a job's fee is tax and surcharge only. The
    Build page says so, and the "Build in" menu shows "no index", not 0.00%."""
    from sqlalchemy import delete
    from app.models import CostIndex
    from app.services import mfg
    from tests.test_manufacturing import _naglfar_x2
    _naglfar_x2(client, seeded, monkeypatch)
    data = lambda: mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data())
    assert res.no_index == [] and "no cost index" not in client.get("/industry/build/plan").text
    hub = mfg.settings(seeded)["build_hub"]
    seeded.execute(delete(CostIndex).where(CostIndex.activity == "manufacturing"))
    seeded.commit()
    mfg.clear_caches()
    res2 = mfg.compute(seeded, data())
    assert {"system": hub, "activity": "manufacturing"} in res2.no_index
    assert all(x["activity"] == "manufacturing" for x in res2.no_index)          # reactions still have theirs
    assert res2.job_cost < res.job_cost
    page = client.get("/industry/build/plan").text
    assert "no cost index" in page and 'href="/industry/build/settings#hubs"' in page
    assert '"no_idx": true' in page and "no cost index" in client.get("/industry/build/build").text

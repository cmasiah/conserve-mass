"""Audit phase A (security and wrong numbers): what was fixed stays fixed."""
import re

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
    q = page.replace("&#34;", '"')
    q = q.replace("\\u2212", "−")
    assert '["Hull bonus", "−15% time", "−3% cost"], ["Rigs T2", "−24.0% time", "−12.0% cost"]' in q and "Raitaru" in q and "(structure, rigs, implants)" in page
    assert "% structure" in client.get(f"/industry/invention/calc?bp={T1BP}").text        # the fee hover shows the bonus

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
    soon = (now + timedelta(minutes=5)).isoformat()
    plates, gel = dict(plates, end_date=soon), dict(gel, end_date=soon)
    sync([gel])
    sync([dict(gel, status="delivered"), plates])
    # (the gel and the plates are delivered before the hulls go in: a part job still running
    # beside its hull job is not that hull's)
    plates, gel = dict(plates, status="delivered"), dict(gel, status="delivered")
    changed, b = sync([plates, gel, hulls])
    assert changed and b["done"] and planner.progress(b)["pct"] == 100 and planner.held_by(b) == {} and planner.made_by(b) == {HULL: 2} and planner.reserved(seeded) == {}   # no material held; its hulls are in its own jobs, left out job by job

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
    assert "Cancelled in game" in client.get("/industry/build/build").text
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
    assert "1 no price" not in client.get("/industry/build/plan").text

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
    assert "1 no price</a>" in page and '["Atmospheric Gases", "no price", "counted as 0"]' in page.replace("&#34;", '"') and 'href="/industry/build/settings#st-buying"' in page
    assert "1 no price</a>" in client.get("/industry/build/buy").text       # on every step
    assert "1 material with no price" in client.get("/").text                             # Home's "Needs you" list
    prices_page = client.get("/industry/build/prices").text
    assert "1 with no price" in prices_page and "Counted as 0" in prices_page

    s = mfg.settings(seeded)
    mfg.save_settings(seeded, {"fixed_buy": {**(s.get("fixed_buy") or {}), f"t{GAS}": 60.0}})
    seeded.commit()
    mfg.clear_caches()
    fixed = mfg.compute(seeded, data())
    assert fixed.unpriced_mats == [] and fixed.profit is not None
    assert "1 no price" not in client.get("/industry/build/plan").text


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
    assert re.search(r'\["Oldest price", "\d+m old", "Jita"\]', fresh.replace("&#34;", '"'))       # the age is on the hover, as a figure
    seeded.get(MarketPrice, TRIT).updated_at = utcnow() - timedelta(days=3, hours=2)
    seeded.commit()
    mfg.clear_caches()
    for step in ("plan", "buy", "sell"):
        page = client.get(f"/industry/build/{step}").text
        assert "prices 3d old" in page and "Oldest price" in page and "3d 2h ago" in page, step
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


# ------------------------------------------------------------------ R1: two writers of one settings row

def test_a_settings_row_changed_as_one_step_loses_nobodys_change(db):
    """Two requests that each read a row, change their copy and write it back: the second
    used to drop the first one's change. change_json takes the write lock before it reads,
    so the second waits and works on what the first one wrote."""
    import threading
    import time
    from app.db import SessionLocal
    from app.services.jump import _get_json, change_json
    order: list[str] = []

    def slow(value):                       # the first writer is still busy when the second arrives
        order.append("first read %d" % value["n"])
        time.sleep(0.4)
        return {"n": value["n"] + 1}

    def first():
        with SessionLocal() as s:
            change_json(s, "test:counter", {"n": 0}, slow)
            s.commit()
            order.append("first wrote")

    def second():
        time.sleep(0.15)
        with SessionLocal() as s:
            change_json(s, "test:counter", {"n": 0}, lambda v: (order.append("second read %d" % v["n"]), {"n": v["n"] + 1})[1])
            s.commit()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert order == ["first read 0", "first wrote", "second read 1"]
    assert _get_json(db, "test:counter", None) == {"n": 2}
    # nothing to change: the row is left alone and its value handed back
    assert change_json(db, "test:counter", {}, lambda v: None) == {"n": 2}
    db.rollback()


def test_a_build_started_while_jobs_are_being_counted_is_not_written_over(client, seeded, monkeypatch):
    """The jobs sync reads the started builds, works out which jobs to count and writes them
    back. A build started by a page in between used to vanish with that write."""
    from app.db import SessionLocal
    from app.services import industry, mfg, planner
    from datetime import timedelta
    from app.db import utcnow
    from tests.test_manufacturing import PART, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "First"})
    seeded.expire_all()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    data = mfg.project_data(mfg.draft(seeded))
    now = utcnow()
    industry._replace_jobs(seeded, "character", 1, [{
        "job_id": 501, "installer_id": 1, "activity_id": 1, "blueprint_type_id": PART + 1000, "product_type_id": PART,
        "runs": 20, "cost": 1.0, "status": "active", "facility_id": 60,
        "start_date": (now + timedelta(minutes=1)).isoformat(), "end_date": (now + timedelta(days=2)).isoformat()}])
    seeded.commit()

    real, fired = planner._uncount_cancelled, []

    def meanwhile(db, everything):          # a page starts a second build while the sync is at work
        if not fired:
            fired.append(True)
            with SessionLocal() as other:
                planner.start(other, "Second", res, data)
                other.commit()
        return real(db, everything)
    monkeypatch.setattr(planner, "_uncount_cancelled", meanwhile)
    assert planner.observe(seeded)
    seeded.commit()
    seeded.expire_all()
    builds = planner.started(seeded)
    assert [b["name"] for b in builds] == ["First", "Second"]          # the page's build is still there
    assert builds[0]["seen"] == {"501": [PART, 20]}                    # and the sync's count is too


# ------------------------------------------------------------------ P4: static files are kept, pages go out compressed

def test_static_files_have_a_cache_lifetime_and_text_goes_out_compressed(client):
    """A stylesheet asked for with this build's ?v= never changes at that address: kept for a
    year, not re-checked on every page. Fonts and pictures: a day. Pages and stylesheets are
    gzip-compressed; pictures are not (they already are)."""
    import re
    page = client.get("/industry/slots")
    assert page.headers["content-encoding"] == "gzip" and "accept-encoding" in page.headers["vary"].lower()
    links = re.findall(r'(?:href|src)="(/static/[^"]+\.(?:css|js)[^"]*)"', page.text)
    assert len(links) > 8 and all("?v=" in u for u in links)             # every stylesheet and script is versioned
    r = client.get(links[0])
    assert r.status_code == 200 and r.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert r.headers["content-encoding"] == "gzip" and r.headers["etag"]
    again = client.get(links[0], headers={"if-none-match": r.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "public, max-age=31536000, immutable"
    bare = client.get(links[0].split("?")[0])                             # no version on the address: checked each time
    assert bare.headers["cache-control"] == "no-cache"
    font = client.get("/static/fonts/Rajdhani-Bold.ttf")
    assert font.status_code == 200 and font.headers["cache-control"] == "public, max-age=86400"
    icon = client.get("/static/favicon.png")
    assert icon.headers["cache-control"] == "public, max-age=86400" and "content-encoding" not in icon.headers
    assert client.get("/static/nope.css?v=1").status_code == 404


# ------------------------------------------------------------------ where a page's time goes

def test_every_page_says_how_long_it_took_and_where(client, seeded, monkeypatch):
    """A Server-Timing header on the app's pages: the whole request, the database's share and
    the named parts of the heavy pages. It is how the next round of speed work is aimed."""
    import re
    from tests.test_manufacturing import _naglfar_x2
    _naglfar_x2(client, seeded, monkeypatch)
    st = client.get("/industry/build/buy").headers["server-timing"]
    parts = dict(re.findall(r"(\w+);dur=([\d.]+)", st))
    assert {"total", "db", "render", "started", "costing", "slots", "gate", "hubs", "model", "prices", "step"} <= set(parts)
    assert float(parts["total"]) >= float(parts["render"]) > 0
    assert re.search(r'db;dur=[\d.]+;desc="\d+ statements"', st)
    assert re.search(r'costing;dur=[\d.]+;desc="(kept|worked out)"', st)
    second = client.get("/industry/build/buy").headers["server-timing"]
    assert 'costing;dur=' in second and 'desc="kept"' in second                    # nothing was written in between
    assert "plan;dur=" in client.get("/hauling-v2").headers["server-timing"]
    assert "rows;dur=" in client.get("/industry/assets").headers["server-timing"]
    assert "server-timing" not in client.get("/static/app.css?v=1").headers       # not for static files
    assert "server-timing" not in client.get("/link").headers                      # nor the page that may be public


def test_a_contract_parked_while_alerts_are_being_sent_stays_on_the_list(db, monkeypatch):
    """The list of contracts waiting for an alert is read, the items are fetched from EVE, and
    the list is written back. One parked during the fetch used to be written over, so its
    alert was never sent."""
    import asyncio
    from app.db import SessionLocal
    from app.esi import client as esi
    from app.services import inbox_alerts
    from app.services.jump import _get_json
    from tests.test_hauls import CORP, _map, _store, bulk_raw
    _map(db)
    _store(db, [bulk_raw(1, 5001, 30, price=2_000_000.0, title="WTS minerals")], authorize=False)
    db.commit()
    assert _get_json(db, inbox_alerts.PENDING_KEY, []) == [1]

    async def get(path, token=None, params=None):      # while EVE is being asked, another contract is parked
        with SessionLocal() as other:
            inbox_alerts.remember(other, 2)
            other.commit()
        return [{"record_id": 100, "type_id": 34, "quantity": 5, "is_included": True}]

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(esi, "get", get)
    monkeypatch.setattr(inbox_alerts.prices, "ensure", noop)
    asyncio.run(inbox_alerts.flush(CORP, "tok"))
    db.expire_all()
    assert _get_json(db, inbox_alerts.PENDING_KEY, []) == [2]         # 1 was sent; 2 still waits for its turn


# ------------------------------------------------------------------ P1: a step works out only what it draws

def _same_page_both_ways(client, monkeypatch, paths):
    """Each page rendered the lean way and the full way must be the same page, byte for byte
    (only the per-request script nonce differs)."""
    import re
    from app.web.routes import workspace
    clean = lambda html: re.sub(r'nonce="[^"]*"', "", html)
    lean_set = set(workspace.LEAN)
    for path in paths:
        for _try in range(2):                           # a clock tick between two renders: look again
            lean = client.get(path)
            monkeypatch.setattr(workspace, "LEAN", set())
            full = client.get(path)
            monkeypatch.setattr(workspace, "LEAN", lean_set)
            if clean(lean.text) == clean(full.text):
                break
        assert lean.status_code == 200 and clean(lean.text) == clean(full.text), path
        assert "hubs;dur=" not in lean.headers["server-timing"] and "hubs;dur=" in full.headers["server-timing"], path


LEAN_PAGES = ("/industry/build/blueprints", "/industry/build/haul", "/industry/build/sell", "/industry/build/sell?whatif=1")


def test_steps_that_skip_the_tree_and_hub_work_draw_the_same_page(client, seeded, monkeypatch):
    """Blueprints, Haul, Sell and the Overview draw neither the tree's tiles nor the hub
    comparison, so those are no longer worked out for them. The pages must not change by a
    byte: a small build, then with a started build and a running job."""
    from datetime import timedelta
    from app.db import utcnow
    from app.services import industry
    from app.web.routes import workspace
    from tests.test_manufacturing import HULL, PART, _naglfar_x2
    assert workspace.LEAN == {"blueprints", "haul", "sell"}
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})
    _same_page_both_ways(client, monkeypatch, LEAN_PAGES)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two Naglfars"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "me": "0", "te": "0"})
    now = utcnow()
    industry._replace_jobs(seeded, "character", 1, [{
        "job_id": 501, "installer_id": 1, "activity_id": 1, "blueprint_type_id": PART + 1000, "product_type_id": PART,
        "runs": 20, "cost": 1.0, "status": "active", "facility_id": 60,
        "start_date": (now + timedelta(minutes=1)).isoformat(), "end_date": (now + timedelta(days=2)).isoformat()}])
    seeded.commit()
    _same_page_both_ways(client, monkeypatch, LEAN_PAGES)


def test_the_lean_steps_draw_the_same_page_on_a_capital_order(client, seeded, monkeypatch):
    """The same, on three capital hulls over deep shared chains."""
    from tests.mfg_big import big_build
    big_build(client, seeded, monkeypatch)
    _same_page_both_ways(client, monkeypatch, LEAN_PAGES)


# ------------------------------------------------------------------ P1/P7: the heavy parts of a Build page are kept

ALL_BUILD_PAGES = ("/industry/build/plan", "/industry/build/blueprints", "/industry/build/buy", "/industry/build/haul",
                   "/industry/build/build", "/industry/build/sell", "/industry/planner")


def _same_page_kept_and_fresh(client, paths):
    """A page drawn from the kept slot plan, buy lists and hub comparison must be the page
    drawn from scratch, byte for byte (only the per-request script nonce differs)."""
    import re
    from app.services import mfg
    clean = lambda html: re.sub(r'nonce="[^"]*"', "", html)
    for path in paths:
        for _try in range(3):                           # a clock tick between two renders: look again
            mfg.clear_caches()
            fresh = client.get(path)                    # worked out, and kept
            before = mfg._parts.hits
            kept = client.get(path)                     # from the kept parts
            assert mfg._parts.hits > before, path       # it really was drawn from them
            if clean(fresh.text) == clean(kept.text):
                break
        assert fresh.status_code == 200 and clean(fresh.text) == clean(kept.text), path


def test_a_build_page_drawn_from_kept_parts_is_the_same_page(client, seeded, monkeypatch):
    """The slot plan, the buy lists with the hand-overs and the hub comparison rest on the
    costed build and the database alone, so they are kept between page loads like the costing
    (every step asks for the same ones). No page may change by a byte: a small build, then with
    a started build, a running job and a typed buy amount; and a saved change drops them."""
    from datetime import timedelta
    from app.db import utcnow
    from app.services import industry, mfg
    from tests.test_manufacturing import HULL, PART, TRIT, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "sell", "type_id": HULL, "value": "3b"})
    _same_page_kept_and_fresh(client, ALL_BUILD_PAGES)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two Naglfars"})
    client.post("/industry/planner/add", data={"csrf": csrf, "type_id": HULL, "units": "1", "me": "0", "te": "0"})
    now = utcnow()
    industry._replace_jobs(seeded, "character", 1, [{
        "job_id": 501, "installer_id": 1, "activity_id": 1, "blueprint_type_id": PART + 1000, "product_type_id": PART,
        "runs": 20, "cost": 1.0, "status": "active", "facility_id": 60,
        "start_date": (now + timedelta(minutes=1)).isoformat(), "end_date": (now + timedelta(days=2)).isoformat()}])
    seeded.commit()
    _same_page_kept_and_fresh(client, ALL_BUILD_PAGES)

    # Anything saved drops the kept parts at once: a typed buy amount shows on the very next load.
    page = client.get("/industry/build/buy").text
    assert 'value="77,777"' not in page
    client.post("/industry/manufacturing/buy-qty", data={"csrf": csrf, "type_id": TRIT, "qty": "77777"})
    assert 'value="77,777"' in client.get("/industry/build/buy").text
    # and a page with a change of its own not saved yet never reads or writes them
    assert mfg.build_key(seeded, {"rows": []}) is not None
    seeded.merge(__import__("app.models", fromlist=["Setting"]).Setting(key="test:unsaved", value="1"))
    seeded.flush()
    assert mfg.build_key(seeded, {"rows": []}) is None
    seeded.rollback()


def test_kept_parts_draw_the_same_pages_on_a_capital_order(client, seeded, monkeypatch):
    """The same, on three capital hulls over deep shared chains."""
    from tests.mfg_big import big_build
    big_build(client, seeded, monkeypatch)
    _same_page_kept_and_fresh(client, ALL_BUILD_PAGES)

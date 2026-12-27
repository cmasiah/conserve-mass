"""Haul planner (hauls phase 3): trips sized to the cargo, chaining only when it saves
jumps, JFs starting where they are, the leg home, your tweaks."""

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


# ------------------------------------------------------------------ cyno-jammed systems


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
    page = client.get(f"/contracts/bulk/{job.id}").text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    return job, page, csrf


def _incursion(db, *system_ids):
    from app.db import utcnow
    from app.services import jump as jsvc
    jsvc._set_json(db, jsvc.INCURSIONS_KEY, {"systems": {str(s): "established" for s in system_ids},
                                             "at": utcnow().isoformat()})
    db.commit()
    jsvc._GRAPHS.clear()


def test_incursion_badges_on_the_job_page_and_hauls_list(client, seeded, monkeypatch):
    from tests.test_hauls import _job_with_goods
    job, _ = _job_with_goods(seeded, monkeypatch)
    _incursion(seeded, 11)                      # LJ-TZW, one of the pickups
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "hv-pill hv-pill-incursion" in page and "Active incursion at pickup LJ-TZW" in page
    assert "hv-pill hv-pill-incursion" in client.get("/contracts?kind=bulk").text
    _incursion(seeded, 2)                       # now the destination, C-N4OD
    assert "can't be delivered until it's gone" in client.get(f"/contracts/bulk/{job.id}").text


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


def test_job_page_header_stations_copy_and_sync(client, seeded, monkeypatch):
    import re
    job = _planner_world(seeded, monkeypatch)
    page = client.get(f"/contracts/bulk/{job.id}").text
    assert "stage-banner" in page and "Stations" in page and "Pickups</h3>" not in page
    assert "data-clip=" in page and "Copy items" in page and "Hull loads" in page and "sync-now" in page
    assert 'class="ore-hud hv hv-page hv-job"' in page and "Plan in Command Center" in page and "/hauls/plan" not in page
    assert "Hover a pickup" not in page and "Done?" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post("/system/sync-now", data={"csrf": csrf, "back": f"/contracts/bulk/{job.id}"}, follow_redirects=False)
    assert r.headers["location"] == f"/contracts/bulk/{job.id}"
    for bad in ("//evil.example", "/\\evil.example"):         # a browser reads both as another site
        r = client.post("/system/sync-now", data={"csrf": csrf, "back": bad}, follow_redirects=False)
        assert r.headers["location"] == "/hauling-v2", bad


def test_job_placards_and_the_value_flip(client, seeded, monkeypatch):
    job = _planner_world(seeded, monkeypatch)
    page = client.get(f"/contracts/bulk/{job.id}").text
    for label in ("Contracts accepted", "Hauled", "Delivered", "Contracted back", "Value", "Delivering to"):
        assert f'k-l">{label}</span>' in page
    assert "valflip" not in page



